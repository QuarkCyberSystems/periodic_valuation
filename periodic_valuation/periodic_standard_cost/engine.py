# Copyright (c) 2026, Quark Cyber Systems
# License: GNU General Public License v3. See license.txt

"""Periodic Standard Cost engine - Frappe port of the V2.03-conformant reference
simulators for the MTD and YTD views. The event log lives in Inventory
Valuation Event rows (STD columns); rollups are recomputed from the log
exactly as the simulators do; settlements are frozen snapshots in Inventory
Period Settlement.

Behavioral contract (DR-05..DR-13):
- receipts at SC with immediate PPV; issues at SC create no variance
- landed cost and invoice differences post into the PPV pool (DR-05)
- boundary revaluation = dated 3-leg triplet; Rev pool settles (DR-12/13)
- Sett back-dated to the period's last day, Sett-Rev on next day 1;
  same-FY full 4-leg reverse, cross-FY inventory-share only (DR-06)
- MTD pools chain the prior live settlement's inventory share; YTD pools are
  own-period + prior-Sett chain (full same-FY, inv-share cross-FY) (DR-07)
- Sett-Reverse may only target the immediately-previous month (DR-08)
- guard rails: PeriodLocked / BackdateLabel / RevalTSCDrift (DR-09)
"""

import calendar
from datetime import date

import frappe
from frappe import _
from frappe.utils import flt, getdate, now_datetime

from periodic_valuation.periodic_standard_cost.config import BD_BY_PRIMARIES, SETT_FAMILY, flags_for
from periodic_valuation.shared.immutable import KERNEL_FLAG
from periodic_valuation.shared.periods import POSTING_ALLOWED_STATES


def r2(x):
	return flt(x, 2)


class PeriodLockedError(frappe.ValidationError):
	pass


class BackdateLabelError(frappe.ValidationError):
	pass


class RevalTSCDriftError(frappe.ValidationError):
	pass


class SettReverseRuleViolation(frappe.ValidationError):
	pass


def get_std_setting(company, key):
	name = frappe.db.get_value("Periodic Standard Cost Settings", {"company": company})
	if not name:
		frappe.throw(
			_("Periodic Standard Cost Settings not configured for company {0}.").format(company),
			title=_("Missing Configuration"),
		)
	return frappe.db.get_value("Periodic Standard Cost Settings", name, key)


def backdate_entry_date(company, today=None):
	"""Posting date of the current-period entries a backdated transaction
	generates - the reversal of a backdated cost change's revaluation and the
	(BD)/(BY) bridging companions of backdated receipts and issues (client
	ticket STD-004, 07/10/2026, DR-59): set by Periodic Standard Cost
	Settings > Revaluation Posting Date - day 1 of the current period ("First
	day of the period") or the day it is entered ("Latest day of the
	period"), the current period being the OPEN Inventory Period (DR-64)."""
	from frappe.utils import get_first_day

	from periodic_valuation.shared.periods import current_period_day

	today = current_period_day(company, today)
	latest = get_std_setting(company, "revaluation_posting_date") in (
		"Latest day of the period", "Last day of the period")
	return today if latest else getdate(get_first_day(today))


def get_settlement_view(company, item_code):
	"""The item's own field is the single operative config. Group/company
	defaults are TEMPLATES: the first time a blank item resolves through one,
	the resolved value is stamped onto the item - later edits to defaults
	never touch existing items (defaults-as-templates model, DR-22)."""
	view = frappe.get_cached_value("Item", item_code, "settlement_view")
	if view in ("MTD", "YTD"):
		return view
	item_group = frappe.get_cached_value("Item", item_code, "item_group")
	group_view = frappe.db.get_value("Item Group", item_group, "default_settlement_view")
	resolved = group_view if group_view in ("MTD", "YTD") else (
		get_std_setting(company, "default_settlement_view") or "MTD"
	)
	frappe.db.set_value("Item", item_code, "settlement_view", resolved, update_modified=False)
	frappe.clear_document_cache("Item", item_code)
	return resolved


def price_from(version):
	"""(year, month) a cost version starts pricing movements in: its valid-from
	month; for a version that switches at its release (DR-50 as amended
	05/10/2026) the release month, and within that month only from its
	effective_from date (see get_active_standard_cost); for a legacy
	period-end switch, the month after the one its revaluation closed."""
	if version.get("price_from_year"):
		return (version.price_from_year, version.price_from_month)
	return (version.valid_from_year, version.valid_from_month)


def get_active_standard_cost(company, item_code, warehouse, posting_date):
	"""Timing Rule A/B: the RELEASED cost version effective at the posting date."""
	d = getdate(posting_date)
	include_wh = frappe.get_cached_value("Item", item_code, "valuation_includes_warehouse")
	rows = frappe.get_all(
		"Item Standard Cost Version",
		filters={
			"company": company,
			"item_code": item_code,
			# an item valued per warehouse is priced by that warehouse's own
			# versions only (DR-78): one without a warehouse, released before
			# such a release was refused, does not stand in for them
			"warehouse": warehouse if include_wh and warehouse else ("in", ("", None)),
			"status": "RELEASED",
		},
		fields=["name", "standard_cost", "valid_from_year", "valid_from_month", "released_on",
			"price_from_year", "price_from_month", "switch_on_release", "effective_from", "effective_to"],
	)
	best = resolve_version(rows, d)
	candidates = [best] if best else []
	if not candidates:
		frappe.throw(
			_("No RELEASED Item Standard Cost Version covers {0} for {1}. Release one before posting.").format(
				posting_date, _("{0} in {1}").format(item_code, warehouse) if include_wh and warehouse else item_code
			),
			title=_("No Standard Cost"),
		)
	_materialize_if_pending(best.name)
	return best


def version_applies(version, day):
	"""Whether a RELEASED version can price `day`: from its prices-from month
	(or, for a switch-at-release version, its switch date), up to its
	Effective To when it has one (DR-57 corrections, DR-63 closed windows)."""
	return price_from(version) <= (day.year, day.month) \
		and not (version.switch_on_release and version.effective_from and day < getdate(version.effective_from)) \
		and not (version.effective_to and day > getdate(version.effective_to))


def resolve_version(rows, day):
	"""The version in force on `day` among `rows`: of those that apply, the
	latest prices-from month, then the latest release. The one rule the cost
	lookup and the version windows (DR-63) both read."""
	day = getdate(day)
	candidates = [x for x in rows if version_applies(x, day)]
	return max(candidates, key=switch_order) if candidates else None


# the zero-value event a cost version records when there is nothing to
# revalue (DR-51) or it is the item's first cost (DR-55)
NOT_ZERO_COST_EVENT = (
	"NOT (source_doctype = 'Item Standard Cost Version' AND COALESCE(total_sc, 0) = 0 "
	"AND COALESCE(qty_adj, 0) = 0)"
)


def switch_order(version):
	"""Sort key of RELEASED versions: the latest prices-from month wins, then
	the latest release. Versions that switched at their release under the
	05/10 rule (switch_on_release) are excluded for dates before their
	switch by the caller; among the versions that apply, the newer release
	is the one in force (DR-55)."""
	return (*price_from(version), version.released_on or "")


def _materialize_if_pending(scv_name):
	"""Lazy backstop for boundary revaluations (M11): if the resolved version
	became effective without its triplet, post it before pricing anything."""
	row = frappe.db.get_value(
		"Item Standard Cost Version", scv_name,
		["revaluation_posted", "valid_from_year", "valid_from_month", "price_from_year", "price_from_month"],
		as_dict=True,
	)
	if not row or row.revaluation_posted or frappe.flags.in_scv_materialize:
		return
	today = getdate(frappe.utils.nowdate())
	if price_from(row) > (today.year, today.month):
		return  # resolving a later month's cost does not bring its boundary forward
	
	frappe.get_doc("Item Standard Cost Version", scv_name).materialize_boundary()


def refresh_event_pools(ive):
	"""A standard-cost event written outside StdEngine.post - the exact
	reversal of an invoice difference or a landed cost - moves its month's
	PPV and revaluation pools as well; refresh the balance's pools as post()
	does (STD-013). Client ticket TSK-2026-01095: a cancelled invoice's 300
	left the PPV Pool at 800 while the settlement read 500."""
	if not ive.get("std_trans"):
		return
	StdEngine(ive.company, ive.item_code, ive.warehouse).refresh_ipb_pools(ive.period_year, ive.period_month)


# Client ticket TSK-2026-01155 (29/11/2026): the balance's Reval Value split
# by what each revaluation row revalued. Rev Reverse takes back an earlier
# month's revaluation of the stock carried in, so it belongs with Rev Beg.
REVAL_SPLIT = {
	"Rev Beg": "reval_beginning_value", "Rev Reverse": "reval_beginning_value",
	"REV In": "reval_receipt_value",
	"REV out": "reval_issue_value", "REV out Reverse": "reval_issue_value",
}
REVAL_SPLIT_FIELDS = ("reval_beginning_value", "reval_receipt_value", "reval_issue_value", "reval_other_value")


def revaluation_split(company, item_code, warehouse, year, month, reval_value):
	"""The month's Reval Value split into beginning balance, receipts, issues
	and the rest (bridges, settlement legs, cost adjustments), read from the
	month's revaluation events. The four always add up to Reval Value.
	Display only."""
	engine = StdEngine(company, item_code, warehouse or None)
	filters = engine._scope_filters()
	filters.update({"period_year": year, "period_month": month, "std_trans": ("in", list(REVAL_SPLIT))})
	out = dict.fromkeys(REVAL_SPLIT_FIELDS, 0.0)
	for e in frappe.get_all("Inventory Valuation Event", filters=filters, fields=["std_trans", "total_sc"]):
		out[REVAL_SPLIT[e.std_trans]] += flt(e.total_sc)
	for f in REVAL_SPLIT_FIELDS[:3]:
		out[f] = r2(out[f])
	out["reval_other_value"] = r2(flt(reval_value) - sum(out[f] for f in REVAL_SPLIT_FIELDS[:3]))
	return out


def assert_month_settleable(company, year, month):
	"""A month is settled once the next month is open - while it is the
	previous-open month (DR-69; SAP: period-end settlement runs after the
	period shift). The settlement's carry into the next month (Sett - Rev,
	dated its day 1) then always lands in an open month; settling the OPEN
	month posted that carry into a month with no period, and its balance
	never received it (UAT, 08/09 and 11/10/2026)."""
	status = frappe.db.get_value("Inventory Period",
		{"company": company, "period_year": year, "period_month": month}, "status")
	# a month with no period at all only exists for engine-level fixtures: a
	# document posting always needs one (assert_posting_allowed)
	if status in ("PREV_OPEN_UNSETTLED", None):
		return
	ny, nm = (year + 1, 1) if month == 12 else (year, month + 1)
	frappe.throw(
		_("{0}-{1:02d} is settled once {2}-{3:02d} is open (Open Next Period); it is {4} now.").format(
			year, month, ny, nm, status or _("not an open period")),
		title=_("Month Not Settleable Yet"),
	)


def std_reason_code(trans, reversal_of=None):
	"""The valuation event's reason, named after the movement (client ticket
	STD-006: every standard-cost event read "std_event")."""
	if trans in ("Sett", "Sett - Delta"):
		return "settlement"
	if trans == "Sett - Rev":
		return "settlement_carry"
	if trans in ("Sett - Reverse", "Sett - Rev - Reverse"):
		return "settlement_reverse"
	if reversal_of:
		return "cancellation"
	if trans.endswith(" - Rev"):
		return "backdate_bridge"
	return {
		"Beg": "opening", "Rec": "receipt", "REC (BD)": "receipt", "REC (BY)": "receipt",
		"Iss": "issue", "Issue (BD)": "issue", "Issue (BY)": "issue",
		"PR": "purchase_return", "SR": "sales_return", "LC": "landed_cost", "TR": "transfer",
		"SR - Future": "previous_period_return", "Rev Fut-Re": "previous_return_adjust",
		"SC+": "count_diff", "SC-": "count_diff",
		"Rev Beg": "revaluation", "REV In": "revaluation", "REV out": "revaluation",
		"Rev Rel": "revaluation", "Rev End": "revaluation",
		"Rev Reverse": "revaluation_reverse", "REV out Reverse": "revaluation_reverse",
	}.get(trans, "std_event")


def settlement_split(sett, carry=False, sign=1):
	"""The PPV / revaluation split a settlement row stands for (client ticket
	STD-007). The settlement row carries the ending-stock and consumption
	shares; its carry into the next month (Sett - Rev) the ending-stock share
	with the opposite sign; a Sett-Reverse row the negation of the row it
	reverses."""
	if carry:
		return {"sett_ppv_es": -sign * flt(sett.ppv_es), "sett_rev_es": -sign * flt(sett.rev_es),
			"sett_ppv_cons": 0, "sett_rev_cons": 0}
	return {"sett_ppv_es": sign * flt(sett.ppv_es), "sett_rev_es": sign * flt(sett.rev_es),
		"sett_ppv_cons": sign * flt(sett.ppv_cons), "sett_rev_cons": sign * flt(sett.rev_cons)}


def ending_stock_at_actual(es_qty, sc, es_var):
	"""Ending stock at actual after settlement: at standard cost plus its share
	of the variance, and per unit (client ticket STD-008)."""
	value = r2(flt(es_qty) * flt(sc) + flt(es_var))
	return {"es_actual_value": value,
		"es_actual_unit_cost": flt(value / flt(es_qty), 6) if flt(es_qty) else 0}


def _derive_std_intent(trans, reversal_of=None):
	if reversal_of:
		return "EXACT_REVERSAL_WITH_REFERENCE"
	if trans in SETT_FAMILY or trans.endswith("Rev") or trans.startswith("Rev") \
			or trans in ("REV In", "REV out", "REV out Reverse"):
		return "SYSTEM_GENERATED"
	if trans in ("PR", "SR", "SR - Future"):
		return "RETURN_WITH_REFERENCE"
	return "NEW_CURRENT_STD_MOVEMENT"


# the movements a warehouse transfer's out-leg posts as (kernel._post_transfer_std)
TRANSFER_OUT_TRANS = ("Iss", "Issue (BD)", "Issue (BY)")


def transfer_target(leg):
	"""The warehouse a transfer out-leg event moved its units to: its paired
	in-leg, posted from the same document row."""
	return frappe.db.get_value("Inventory Valuation Event", {
		"source_doctype": leg.source_doctype, "source_docname": leg.source_docname,
		"source_detail_name": leg.source_detail_name, "item_code": leg.item_code,
		"reason_code": "transfer", "qty_adj": (">", 0), "reversal_of": ("is", "not set")}, "warehouse")


class StdEngine:
	"""Event-log engine for one valuation scope (company, item [, warehouse])."""

	def __init__(self, company, item_code, warehouse=None):
		self.company = company
		self.item_code = item_code
		self.include_warehouse = frappe.get_cached_value(
			"Item", item_code, "valuation_includes_warehouse"
		)
		self.warehouse = (warehouse or "") if self.include_warehouse else ""
		self.physical_warehouse = warehouse
		self.view = get_settlement_view(company, item_code)

	# ------------------------------------------------------------------ query
	def _scope_filters(self):
		filters = {"company": self.company, "item_code": self.item_code, "is_cancelled": 0}
		if self.include_warehouse:
			filters["warehouse"] = self.physical_warehouse
		return filters

	def events(self, extra=None):
		filters = self._scope_filters()
		filters["std_trans"] = ("!=", "")
		if extra:
			filters.update(extra)
		return frappe.get_all(
			"Inventory Valuation Event",
			filters=filters,
			fields=["name", "std_trans", "period_year", "period_month", "qty_adj",
				"total_sc", "total_ac", "in_flag", "out_flag", "ppv_with_sett",
				"ppv_without_sett", "rev_flag", "creation", "posting_date"],
			order_by="creation asc",
		)

	def settlements(self, live_only=False):
		filters = {
			"company": self.company, "item_code": self.item_code,
			"warehouse": self.warehouse or "",
		}
		if live_only:
			filters["cancelled"] = 0
		return frappe.get_all(
			"Inventory Period Settlement",
			filters=filters,
			fields=["*"],
			order_by="creation asc",
		)

	def is_period_locked(self, year, month):
		"""A period is locked once a live settlement exists for it (DR-08)."""
		return bool(
			frappe.db.exists(
				"Inventory Period Settlement",
				{
					"company": self.company, "item_code": self.item_code,
					"warehouse": self.warehouse or "", "period_year": year,
					"period_month": month, "cancelled": 0,
				},
			)
		)

	# ------------------------------------------------------------------ post
	def post(self, *, trans, posting_date, qty=None, sc=None, ac=None, source,
			entry_date=None, ref="", t_sc_override=None, t_ac_override=None,
			cost_version=None, post_gl=True, qty_adj_override=None, reversal_of=None,
			posting_intent=None, exchange_rate_at_receipt=None, fx_variance=0.0, extra=None,
			offset_account=None):
		"""Append one STD event (and its GL unless Sett-family)."""
		flags = flags_for(trans, self.view)
		pst = getdate(posting_date)
		ent = getdate(entry_date) if entry_date else getdate(frappe.utils.nowdate())

		if trans not in SETT_FAMILY and self.is_period_locked(pst.year, pst.month):
			raise PeriodLockedError(
				_(
					"Cannot post {0} dated {1}: period {2}-{3:02d} is settled. "
					"Reverse the settlement first (previous month only) or post a forward correction."
				).format(trans, posting_date, pst.year, pst.month)
			)

		# The (BD)/(BY) label rule classifies a NEW posting by when it is entered.
		# An exact reversal is a mirror: it inherits the original's label by
		# definition, and its date is set by the period-state rule in
		# reverse_event (original date while the period is open, current date once
		# it is settled) - not by backdate classification. Applying this check to
		# a mirror made a backdated receipt or issue impossible to undo at all:
		# Create Cancellation is the only sanctioned undo under STD and it failed
		# with this internal label error.
		# "Same month" is the current period's month - the OPEN Inventory
		# Period, not the calendar (DR-64)
		from periodic_valuation.shared.periods import current_period_day

		cur = current_period_day(self.company, ent)
		if reversal_of is None and trans in BD_BY_PRIMARIES \
				and (pst.month, pst.year) == (cur.month, cur.year):
			raise BackdateLabelError(
				_(
					"{0} is only for cross-month backdates. Same-month backdates post as plain "
					"Rec/Iss at the current standard cost with no companion."
				).format(trans)
			)

		if qty_adj_override is not None:
			qty_adj = flt(qty_adj_override)
		elif trans.endswith("Rev") or trans.startswith("Rev") or trans.startswith("Sett") or qty is None:
			qty_adj = 0.0
		else:
			qty_adj = flt(qty) if flags.mvt == "In" else (-flt(qty) if flags.mvt == "Out" else 0.0)

		total_sc = t_sc_override if t_sc_override is not None else r2((sc or 0) * qty_adj)
		total_ac = t_ac_override if t_ac_override is not None else r2((ac or 0) * qty_adj)
		# UOM rounding residual (plan, rounding sequence step 4): qty x unit cost
		# minus the rounded line amount. Sub-cent by construction, so it cannot
		# be booked to GL; it is recorded on the event and a residual larger than
		# the tolerance is a data fault (UOM conversion) and blocks the posting.
		rounding_residual = 0.0
		if t_sc_override is None and sc is not None and qty_adj:
			rounding_residual = flt(flt(sc) * qty_adj - total_sc, 6)
			tolerance = get_std_setting(self.company, "uom_rounding_tolerance")
			tolerance = 0.01 if tolerance is None else flt(tolerance)
			if abs(rounding_residual) > tolerance:
				frappe.throw(
					_("Rounding residual {0} on {1} x {2} exceeds the UOM rounding tolerance {3}; check the item's UOM conversion.").format(
						rounding_residual, qty_adj, sc, tolerance
					),
					title=_("UOM Rounding Tolerance"),
				)

		# the revaluation of units moved out by transfer posts on its own, per
		# target warehouse (DR-77); the drift guard measures the rest
		if trans in ("Rev Beg", "REV In", "REV out") and t_sc_override is not None \
				and sc is not None and ac is not None and (extra or {}).get("reason_code") != "transfer":
			expected_qty = self._reval_qty_at(trans, ent, sc_new=flt(sc), sc_old=flt(ac))
			# the out bucket can be net NEGATIVE (SC+ dominated) - compare magnitudes
			expected = abs(abs(flt(sc) - flt(ac)) * expected_qty)
			if abs(abs(total_sc) - expected) > 0.01:
				raise RevalTSCDriftError(
					_("{0} amount {1} does not match |SC delta| x categorized qty = {2}.").format(
						trans, abs(total_sc), r2(expected)
					)
				)

		frappe.flags[KERNEL_FLAG] = True
		try:
			ive = frappe.get_doc({
				"doctype": "Inventory Valuation Event",
				"company": self.company,
				"item_code": self.item_code,
				"warehouse": self.physical_warehouse,
				"period_year": pst.year,
				"period_month": pst.month,
				"posting_date": posting_date,
				"entry_date": now_datetime(),
				"source_doctype": source[0],
				"source_docname": source[1],
				"source_detail_name": source[2] if len(source) > 2 else None,
				"reason_code": std_reason_code(trans, reversal_of),
				"posting_intent": posting_intent or _derive_std_intent(trans, reversal_of),
				"std_trans": trans,
				"qty_adj": qty_adj,
				"qty_basis": abs(qty_adj),
				"standard_cost": sc,
				"actual_cost": ac,
				"total_sc": r2(total_sc),
				"total_ac": r2(total_ac),
				"value_delta": 0,  # inventory effect tracked via GL legs / IPB below
				"in_flag": flags.in_flag,
				"out_flag": flags.out_flag,
				"ppv_with_sett": flags.ppvw,
				"ppv_without_sett": flags.ppvwo,
				"rev_flag": flags.rev,
				"settlement_ref": str(ref) if ref else "",
				"cost_version": cost_version,
				"reversal_of": reversal_of,
				"exchange_rate_at_receipt": exchange_rate_at_receipt,
				"fx_variance": r2(fx_variance) if fx_variance else 0,
				"rounding_residual": rounding_residual,
				**(extra or {}),
			}).insert(ignore_permissions=True)
		finally:
			frappe.flags[KERNEL_FLAG] = False

		if post_gl and trans not in SETT_FAMILY:
			self._post_gl(ive, trans, total_sc, total_ac, offset_override=offset_account)
		self.refresh_ipb_pools(pst.year, pst.month)
		return ive

	def refresh_ipb_pools(self, year, month):
		"""Client ticket STD-013 (DR-58): the period balance shows the PPV and
		revaluation pools as they stand after every valuation event, not only
		as stamped at settlement. Display only: nothing reads them back.

		MTD: the month's pools as the settlement reads them (pool_ppv /
		pool_rev - the month's own rows plus the previous month's settled
		carry). YTD (client, 07/10/2026: "should be accumulated across the
		Year"): the year-opening carry plus every PPV / revaluation row of the
		year up to the month, whether or not the months in between have
		settled - once they have, the same figure the YTD settlement reads. A
		posting moves every later month's year-to-date figure, so YTD
		refreshes the rest of the year too."""
		filters = {
			"company": self.company, "item_code": self.item_code,
			"warehouse": self.warehouse or "", "period_year": year,
			"period_month": month if self.view != "YTD" else (">=", month),
		}
		# months in order: a YTD row sums the split of the months before it
		for row in frappe.get_all("Inventory Period Balance", filters=filters,
				fields=["name", "period_month", "reval_value"], order_by="period_month asc"):
			ppv, rev = self._display_pools(year, row.period_month)
			values = {"ppv_pool": r2(ppv), "rev_pool": r2(rev)}
			frappe.db.set_value("Inventory Period Balance", row.name, revaluation_split(
				self.company, self.item_code, self.physical_warehouse, year, row.period_month,
				row.reval_value), update_modified=False)
			if self.view == "YTD":
				values.update(self._ytd_balance(year, row.period_month))
			frappe.db.set_value("Inventory Period Balance", row.name, values, update_modified=False)

	YTD_SUMS = ("receipt_qty", "receipt_value", "issue_qty", "issue_value",
		"adjust_qty", "adjust_value", "reval_value", *REVAL_SPLIT_FIELDS,
		"reversed_from_previous_qty", "reversed_from_previous_value")

	def _ytd_balance(self, year, month):
		"""Client ticket STD-013, reopened 08/10/2026 ("all fields in the period
		balance should be accumulated in STD YTD"): the balance's Year to Date
		section - the year's opening (its first month's), every movement field
		summed over the year's months up to this one, and this month's closing.
		The monthly fields stay as they are: the period-close gates and the
		next month's opening read them. Display only."""
		rows = frappe.get_all("Inventory Period Balance",
			filters={"company": self.company, "item_code": self.item_code,
				"warehouse": self.warehouse or "", "period_year": year, "period_month": ("<=", month)},
			fields=["period_month", "opening_qty", "opening_value", "closing_qty", "closing_value",
				*self.YTD_SUMS],
			order_by="period_month asc")
		if not rows:
			return {}
		first, last = rows[0], rows[-1]
		out = {"resolved_settlement_view": "YTD",
			"ytd_opening_qty": flt(first.opening_qty), "ytd_opening_value": r2(first.opening_value),
			"ytd_closing_qty": flt(last.closing_qty), "ytd_closing_value": r2(last.closing_value)}
		for f in self.YTD_SUMS:
			total = sum(flt(r.get(f)) for r in rows)
			out[f"ytd_{f}"] = r2(total) if f.endswith("value") else total
		return out

	def _display_pools(self, year, month):
		if self.view != "YTD":
			return self.pool_ppv(year, month), self.pool_rev(year, month)
		cond = "period_year = %(y)s AND period_month <= %(m)s AND {} = 1"
		ppv = self._sum("total_ac - total_sc", cond.format("ppv_without_sett"), {"y": year, "m": month})
		rev = self._sum("total_ac - total_sc", cond.format("rev_flag"), {"y": year, "m": month})
		opening = self._last_live_settlement_in_year(year - 1)
		if opening:
			# the prior year's December inventory share opens this year's pools
			# (DR-16 carry; zero under FULL_SETTLE_AT_YEAR_END)
			ppv += flt(opening.ppv_es)
			rev += flt(opening.rev_es)
		return ppv, rev

	# -------------------------------------------------------------- GL legs
	def accounts(self):
		from periodic_valuation.shared.accounts import get_inventory_account

		company = self.company
		return frappe._dict(
			stock=get_inventory_account(company, self.item_code, self.physical_warehouse),
			ppv=get_std_setting(company, "ppv_account"),
			reserve=get_std_setting(company, "std_reval_reserve_account"),
			cogs_adj=get_std_setting(company, "cogs_adjustment_account"),
			customer_cogs=get_std_setting(company, "customer_cogs_account")
				or frappe.get_cached_value("Company", company, "default_expense_account"),
			fy_carry=get_std_setting(company, "fy_carry_forward_account"),
			cogs=frappe.get_cached_value("Company", company, "default_expense_account"),
			grir=frappe.get_cached_value("Company", company, "stock_received_but_not_billed"),
			stock_adj=frappe.get_cached_value("Company", company, "stock_adjustment_account"),
		)

	def _legs(self, trans, s, u, a, settlement=None, offset_override=None):
		"""Port of gl_legs_for_event: [(account, signed_amount)] (+Dr / -Cr)."""
		if trans == "Beg":
			return [(a.stock, s), (a.ppv, u - s), (a.fy_carry, -u)]
		if trans in ("Rec", "REC (BD)", "REC (BY)"):
			return [(a.stock, s), (a.ppv, u - s), (offset_override or a.grir, -u)]
		if trans in ("Iss", "Issue (BD)", "Issue (BY)"):
			return [(offset_override or a.cogs, -s), (a.stock, s)]
		if trans == "PR":
			# reverses the original receipt's PPV: u,s are negative on returns
			return [(a.stock, s), (a.ppv, u - s), (offset_override or a.grir, -u)]
		if trans == "SR":
			return [(a.stock, s), (a.customer_cogs, -s)]
		if trans == "TR":
			# company-scope transfer between warehouses on different inventory
			# accounts: each leg moves its own warehouse's account against the
			# transfer clearing account (nets to zero on the transfer)
			return [(a.stock, s), (offset_override, -s)] if offset_override else []
		if trans == "LC":
			return [(a.ppv, u), (offset_override or a.grir, -u)]
		if trans == "SC+":
			return [(a.stock, s), (offset_override or a.stock_adj, -s)]
		if trans == "SC-":
			return [(offset_override or a.stock_adj, -s), (a.stock, s)]
		if trans in ("Rev Beg", "REV In", "Rev End", "Rev Rel", "Rev Reverse", "REC (BD) - Rev", "REC (BY) - Rev",
				"Return - Rev"):
			return [(a.stock, s), (a.reserve, -s)]
		if trans in ("REV out", "REV out Reverse"):
			# t_sc convention: -(delta x out_qty). SC increase (delta>0) -> s<0 ->
			# Dr COGS Adjustment / Cr Stock; SC decrease flips both legs. Units
			# moved out by transfer: the Stock Transfer Clearing Account, which
			# the target's transfer variance empties (DR-77)
			return [(offset_override or a.cogs_adj, -s), (a.stock, s)]
		if trans == "Issue (BD) - Rev":
			# same-FY: consumption tops up at current SC and inventory gives
			# back the triplet's overshoot on the departed units (workbooks:
			# MTD r26, YTD issue-backdated r34 - COGS <-> Inventory); a
			# transfer's out-leg tops up the target's transfer variance through
			# the clearing account instead (DR-77)
			return [(offset_override or a.cogs_adj, -s), (a.stock, s)]
		if trans == "Issue (BY) - Rev":
			# cross-FY: prior-FY COGS is closed - Inventory <-> Reserve
			return [(a.reserve, -s), (a.stock, s)]
		if settlement is not None:
			es, out = flt(settlement.es_var), flt(settlement.out_var)
			ppv, rev = flt(settlement.ppv_pool), flt(settlement.rev_pool)
			ppv_es, rev_es = flt(settlement.ppv_es), flt(settlement.rev_es)
			xfy = settlement.period_month == 12
			if trans == "Sett":
				return [(a.stock, es), (a.cogs_adj, out), (a.ppv, -ppv), (a.reserve, -rev)]
			if trans == "Sett - Rev":
				# the carryover mirrors what the view's chain re-imports:
				# MTD re-imports the inventory share only (workbook v2.05 r19),
				# YTD same-FY re-imports the full pool -> full 4-leg mirror;
				# cross-FY is inventory-share only in both views (DR-06)
				if xfy or self.view == "MTD":
					# reserve leg balances: ppv_es/rev_es are rounded shares
					# and must sum exactly to es_var for a zero-sum row
					return [(a.stock, -es), (a.ppv, ppv_es), (a.reserve, r2(es - ppv_es))]
				return [(a.stock, -es), (a.cogs_adj, -out), (a.ppv, ppv), (a.reserve, rev)]
			if trans == "Sett - Reverse":
				return [(a.stock, -es), (a.cogs_adj, -out), (a.ppv, ppv), (a.reserve, rev)]
			if trans == "Sett - Rev - Reverse":
				# exact negation of whichever Sett - Rev shape was posted above,
				# so a cancelled settlement leaves no residue on any account
				if xfy or self.view == "MTD":
					return [(a.stock, es), (a.ppv, -ppv_es), (a.reserve, -r2(es - ppv_es))]
				return [(a.stock, es), (a.cogs_adj, out), (a.ppv, -ppv), (a.reserve, -rev)]
		return []

	def _post_gl(self, ive, trans, total_sc, total_ac, settlement=None, offset_override=None,
			posting_date=None, fx_variance=0.0):
		a = self.accounts()
		legs = self._legs(trans, flt(total_sc), flt(total_ac), a, settlement, offset_override)
		if trans == "LC" and r2(fx_variance):
			# IFRS: the exchange movement between receipt and invoice is never
			# inventory or PPV - it goes to Exchange Gain/Loss, and the offset
			# (GR/IR) carries the full base-currency difference
			fx_account = frappe.get_cached_value("Company", self.company, "exchange_gain_loss_account")
			offset = offset_override or a.grir
			legs = [(a.ppv, flt(total_ac)), (fx_account, r2(fx_variance)),
				(offset, -r2(flt(total_ac) + fx_variance))]
		# each leg carries the event's source row attribution; a settlement
		# event belongs to no row and stays on the company cost centre
		from periodic_valuation.shared.event_gl import post_event_gl

		post_event_gl(
			ive,
			[(account, amount, a.stock if account != a.stock else a.ppv) for account, amount in legs],
			posting_date=posting_date or ive.posting_date, company=self.company,
			remarks=_("STD event {0} ({1})").format(ive.name, trans),
		)
		# the period-close gates compare IVE.value_delta against inventory-account
		# GL - record this event's net stock effect (B1 audit fix)
		stock_net = sum(a2 for acct, a2 in legs if acct == a.stock)
		if r2(stock_net):
			frappe.db.set_value("Inventory Valuation Event", ive.name,
				"value_delta", r2(stock_net), update_modified=False)

	# ------------------------------------------------------------- rollups
	def _sum(self, expr, cond, params):
		wh_cond = " AND warehouse = %(warehouse)s" if self.include_warehouse else ""
		params = dict(params, company=self.company, item_code=self.item_code,
			warehouse=self.physical_warehouse)
		return flt(frappe.db.sql(
			f"""SELECT COALESCE(SUM({expr}), 0) FROM `tabInventory Valuation Event`
			WHERE company = %(company)s AND item_code = %(item_code)s AND is_cancelled = 0
				AND COALESCE(std_trans, '') != ''{wh_cond} AND {cond}""",
			params,
		)[0][0], 6)

	def has_history(self):
		"""Any valuation event that moved quantity or value. The zero-value
		event a cost version records (first cost, or a change with nothing to
		revalue - DR-51 / DR-55) is a log entry, not history: an opening
		Stock Reconciliation still belongs to such a scope."""
		wh_cond = " AND warehouse = %(warehouse)s" if self.include_warehouse else ""
		return bool(frappe.db.sql(
			f"""SELECT 1 FROM `tabInventory Valuation Event`
			WHERE company = %(company)s AND item_code = %(item_code)s AND is_cancelled = 0
				AND COALESCE(std_trans, '') != ''{wh_cond} AND {NOT_ZERO_COST_EVENT} LIMIT 1""",
			{"company": self.company, "item_code": self.item_code, "warehouse": self.physical_warehouse},
		))

	def _periods_present(self):
		# the zero-value cost-version events (DR-51 / DR-55) carry no quantity
		# or value, so they never make a month one that holds something
		wh_cond = " AND warehouse = %(warehouse)s" if self.include_warehouse else ""
		rows = frappe.db.sql(
			f"""SELECT DISTINCT period_year, period_month FROM `tabInventory Valuation Event`
			WHERE company = %(company)s AND item_code = %(item_code)s AND is_cancelled = 0
				AND COALESCE(std_trans, '') != ''{wh_cond} AND {NOT_ZERO_COST_EVENT}""",
			{"company": self.company, "item_code": self.item_code,
			 "warehouse": self.physical_warehouse},
		)
		return sorted((int(y), int(m)) for y, m in rows)

	# ---- MTD rollups (month-scoped, Beg chains from prior period's End).
	# Beg opening events belong to the month's BEGINNING bucket so the go-live
	# month's settlement base (beg + in) includes the opening quantity.
	def beg_qty_mtd(self, year, month):
		prior = [p for p in self._periods_present() if p < (year, month)]
		base = self.end_qty_mtd(*prior[-1]) if prior else 0.0
		return base + self._sum(
			"qty_adj", "period_year = %(y)s AND period_month = %(m)s AND std_trans = 'Beg'",
			{"y": year, "m": month},
		)

	def end_qty_mtd(self, year, month):
		return self.beg_qty_mtd(year, month) + self._sum(
			"qty_adj",
			"period_year = %(y)s AND period_month = %(m)s AND std_trans != 'Beg'",
			{"y": year, "m": month},
		)

	def in_qty_mtd(self, year, month, before=None):
		cond = "period_year = %(y)s AND period_month = %(m)s AND in_flag = 1"
		if before:
			cond += " AND creation < %(before)s"
		return self._sum("qty_adj", cond, {"y": year, "m": month, "before": before})

	def out_qty_mtd(self, year, month, before=None):
		cond = "period_year = %(y)s AND period_month = %(m)s AND out_flag = 1"
		if before:
			cond += " AND creation < %(before)s"
		return self._sum("qty_adj", cond, {"y": year, "m": month, "before": before})

	def own_ppv(self, year, month, before=None):
		cond = "period_year = %(y)s AND period_month = %(m)s AND ppv_without_sett = 1"
		if before:
			cond += " AND creation < %(before)s"
		return self._sum("total_ac - total_sc", cond, {"y": year, "m": month, "before": before})

	def own_rev(self, year, month, before=None):
		cond = "period_year = %(y)s AND period_month = %(m)s AND rev_flag = 1"
		if before:
			cond += " AND creation < %(before)s"
		return self._sum("total_ac - total_sc", cond, {"y": year, "m": month, "before": before})

	# ---- YTD rollups (FY-cumulative)
	def _beg_events(self, year):
		return self.events({"std_trans": "Beg", "period_year": year})

	def _last_live_settlement_in_year(self, year):
		rows = [s for s in self.settlements(live_only=True) if s.period_year == year]
		return max(rows, key=lambda s: s.period_month) if rows else None

	def beg_qty_ytd(self, year):
		beg = sum(flt(e.qty_adj) for e in self._beg_events(year))
		if beg:
			return beg
		prior = self._last_live_settlement_in_year(year - 1)
		return flt(prior.es_qty) if prior else 0.0

	def beg_value_ytd(self, year):
		beg = sum(flt(e.total_sc) for e in self._beg_events(year))
		if beg:
			return beg
		prior = self._last_live_settlement_in_year(year - 1)
		if not prior:
			return 0.0
		return flt(prior.beg_value_sc) + flt(prior.in_value_sc) + flt(prior.ppv_es) + flt(prior.rev_es)

	def in_qty_ytd(self, year, month, before=None):
		cond = "period_year = %(y)s AND period_month <= %(m)s AND in_flag = 1"
		if before:
			cond += " AND creation < %(before)s"
		return self._sum("qty_adj", cond, {"y": year, "m": month, "before": before})

	def in_value_ytd(self, year, month, before=None):
		cond = "period_year = %(y)s AND period_month <= %(m)s AND in_flag = 1"
		if before:
			cond += " AND creation < %(before)s"
		return self._sum("total_sc", cond, {"y": year, "m": month, "before": before})

	def out_qty_ytd(self, year, month, before=None):
		cond = "period_year = %(y)s AND period_month <= %(m)s AND out_flag = 1"
		if before:
			cond += " AND creation < %(before)s"
		return self._sum("qty_adj", cond, {"y": year, "m": month, "before": before})

	def end_qty_ytd(self, year, month, before=None):
		cond = "period_year = %(y)s AND period_month <= %(m)s"
		if before:
			cond += " AND creation < %(before)s"
		own = self._sum("qty_adj", cond, {"y": year, "m": month, "before": before})
		if self._beg_events(year):
			return own
		prior = self._last_live_settlement_in_year(year - 1)
		return own + (flt(prior.es_qty) if prior else 0.0)

	def _prior_live_settlement(self, year, month):
		"""Newest LIVE settlement strictly before (year, month) - scans past
		cancelled/skipped months so the chain never silently drops (M5)."""
		rows = [s for s in self.settlements(live_only=True)
			if (s.period_year, s.period_month) < (year, month)]
		return max(rows, key=lambda s: (s.period_year, s.period_month, s.creation)) if rows else None

	def pool_ppv(self, year, month, before=None):
		if self.view == "MTD":
			own = self.own_ppv(year, month, before)
			prior = self._prior_live_settlement_mtd(year, month)
			return own + (flt(prior.ppv_es) if prior else 0.0)
		own = self.own_ppv(year, month, before)
		prior = self._prior_live_settlement(year, month)
		if not prior:
			return own
		return own + (flt(prior.ppv_pool) if prior.period_year == year else flt(prior.ppv_es))

	def pool_rev(self, year, month, before=None):
		if self.view == "MTD":
			own = self.own_rev(year, month, before)
			prior = self._prior_live_settlement_mtd(year, month)
			return own + (flt(prior.rev_es) if prior else 0.0)
		own = self.own_rev(year, month, before)
		prior = self._prior_live_settlement(year, month)
		if not prior:
			return own
		return own + (flt(prior.rev_pool) if prior.period_year == year else flt(prior.rev_es))

	def _prior_live_settlement_mtd(self, year, month):
		"""MTD carry is ADJACENT-month only: the Sett-Rev lands on day 1 of the
		month after the settled one, so its inventory share belongs to THAT
		month's pool. A later month re-imports nothing until its own previous
		month settles (workbook v2.05: Apr pool = own 400, Feb's carry stays
		in unsettled March)."""
		py, pm = (year - 1, 12) if month == 1 else (year, month - 1)
		rows = [s for s in self.settlements(live_only=True)
			if (s.period_year, s.period_month) == (py, pm)]
		return max(rows, key=lambda s: s.creation) if rows else None

	# ---- reval qty categorization (drift guard, client-verified)
	def _reval_qty_at(self, trans, ent, *, sc_new, sc_old):
		if self.view == "MTD":
			# DR-12: MTD reval buckets are MONTH-scoped - Beg = prior month's
			# end (+ any Beg openings), In/Out = month-to-date at the moment
			beg = self.beg_qty_mtd(ent.year, ent.month)
			in_qty = out_qty = 0.0
			for e in self.events({"period_year": ent.year, "period_month": ent.month}):
				if getdate(e.posting_date) > ent or not flt(e.qty_adj):
					continue
				if e.std_trans in ("Rec", "REC (BD)", "REC (BY)", "PR", "SR - Future"):
					in_qty += flt(e.qty_adj)
				elif e.std_trans in ("Iss", "Issue (BD)", "Issue (BY)", "SC-", "SR", "SC+"):
					out_qty += -flt(e.qty_adj)
			if trans == "REV out":
				out_qty -= sum(self.moved_out_qty(ent.year, ent.month, until=ent).values())
			return {"Rev Beg": beg, "REV In": in_qty, "REV out": out_qty}.get(trans, 0.0)

		year = ent.year
		beg_events = [e for e in self._beg_events(year) if getdate(e.posting_date) <= ent]
		if beg_events:
			beg = sum(flt(e.qty_adj) for e in beg_events)
		else:
			beg = self._sum("qty_adj", "period_year < %(y)s", {"y": year})
		in_qty = out_qty = 0.0
		for e in self.events({"period_year": year}):
			# exclude only FUTURE postings; same-day events already in the log
			# are part of the state being revalued
			if getdate(e.posting_date) > ent or not flt(e.qty_adj):
				continue
			if e.std_trans in ("Rec", "REC (BD)", "REC (BY)", "PR", "SR - Future"):
				in_qty += flt(e.qty_adj)
			elif e.std_trans in ("Iss", "Issue (BD)", "Issue (BY)", "SC-"):
				out_qty += -flt(e.qty_adj)
			elif e.std_trans in ("SR", "SC+"):
				out_qty += -flt(e.qty_adj)
		if trans == "REV out":
			out_qty -= sum(self.moved_out_qty(year, until=ent).values())
		return {"Rev Beg": beg, "REV In": in_qty, "REV out": out_qty}.get(trans, 0.0)

	def moved_out_qty(self, year, month=None, until=None):
		"""Units this warehouse moved out by warehouse transfer - the transfer
		out-legs, net of their cancellations - in the month (`month` given,
		MTD) or the year, posted on or before `until`: {target warehouse:
		qty}. A revaluation of the source's issues gives these units' share to
		the target's transfer variance, not to COGS Adjustment (DR-77). Only
		an item valued per warehouse moves stock between scopes."""
		if not self.include_warehouse:
			return {}
		filters = dict(self._scope_filters(), period_year=year, std_trans=("in", TRANSFER_OUT_TRANS))
		if month:
			filters["period_month"] = month
		moved = {}
		for e in frappe.get_all("Inventory Valuation Event", filters=filters,
				fields=["name", "item_code", "qty_adj", "reason_code", "reversal_of", "posting_date",
					"source_doctype", "source_docname", "source_detail_name"]):
			if until and getdate(e.posting_date) > getdate(until):
				continue
			leg = e
			if e.reason_code != "transfer":
				if not e.reversal_of:
					continue
				leg = frappe.db.get_value("Inventory Valuation Event", e.reversal_of,
					["name", "item_code", "reason_code", "source_doctype", "source_docname", "source_detail_name"],
					as_dict=True)
				if not leg or leg.reason_code != "transfer":
					continue
			target = transfer_target(leg)
			if target:
				moved[target] = moved.get(target, 0.0) - flt(e.qty_adj)
		return {w: q for w, q in moved.items() if flt(q, 6)}

	# --------------------------------------------------------- close period
	def _assert_prior_fy_closed(self, year):
		"""Year-end gate: a new fiscal year may not settle while the prior
		year's December is live-unsettled with stock or an open pool - the
		carry (inventory-share Sett-Rev on Jan 1) would silently never seed."""
		prev = year - 1
		if not any(p[0] == prev for p in self._periods_present()):
			return
		if self.is_period_locked(prev, 12):
			return
		if self.end_qty_mtd(prev, 12) > 0 or flt(self.pool_ppv(prev, 12)) \
				or flt(self.pool_rev(prev, 12)):
			frappe.throw(
				_(
					"Fiscal year {0} is not closed for {1}: December {0} is unsettled with "
					"stock or an open variance pool. Run STD Year End Close for {0} first."
				).format(prev, self.item_code),
				title=_("Year End Open"),
			)

	def _lock_for_settlement(self, year, month):
		"""Serialize settlements on this scope's period(s): row-lock the company's
		Inventory Period rows for the month (every month of the fiscal year for a
		YTD scope, whose pool reads the whole year - plan, YTD lock scope), falling
		back to the company's settings row when no period row exists. Held to
		commit/rollback; a concurrent close then waits and re-checks the lock
		state instead of settling the same scope twice (plan TC16 / TC35).
		Deadlock-safe: rows are always taken in (year, month) order."""
		filters = {"company": self.company, "period_year": year}
		if self.view != "YTD":
			filters["period_month"] = month
		rows = frappe.get_all("Inventory Period", filters=filters, pluck="name",
			order_by="period_year asc, period_month asc")
		if rows:
			frappe.db.sql("SELECT name FROM `tabInventory Period` WHERE name IN %s ORDER BY name FOR UPDATE",
				(tuple(rows),))
			return rows
		settings = frappe.db.get_value("Periodic Standard Cost Settings", {"company": self.company}, "name")
		if settings:
			frappe.db.sql("SELECT name FROM `tabPeriodic Standard Cost Settings` WHERE name = %s FOR UPDATE",
				(settings,))
		return [settings] if settings else []

	def settlement_basis(self, year, month):
		"""The quantity the month's settlement shares its pool over (beg + in,
		view-aware). Nothing to settle when it is not positive."""
		if self.view == "MTD":
			return flt(self.beg_qty_mtd(year, month)) + flt(self.in_qty_mtd(year, month))
		return flt(self.beg_qty_ytd(year)) + flt(self.in_qty_ytd(year, month))

	def needs_settlement(self, year, month):
		"""Settleable and not yet settled: the one test the freeze gate (DR-47)
		and the settlement order check (STD-016) share."""
		return not self.is_period_locked(year, month) and self.settlement_basis(year, month) > 0

	def _assert_previous_settled(self, year, month):
		"""Months settle in order (client ticket STD-016, 08/10/2026: "Settlement
		was executed for October 2026, but September 2026 were not settled"):
		the previous month's settlement feeds this one - its ending-stock share
		is this month's carry (MTD) and this month re-settles the year to date
		(YTD). While the previous month is still open and this item has
		something to settle there, this month cannot be settled. A frozen
		month is settled by its freeze gate."""
		py, pm = (year - 1, 12) if month == 1 else (year, month - 1)
		status = frappe.db.get_value("Inventory Period",
			{"company": self.company, "period_year": py, "period_month": pm}, "status")
		if status in (None, "SETTLED_FROZEN"):
			return
		if self.needs_settlement(py, pm):
			frappe.throw(
				_("{0}: settle {1}-{2:02d} first. Its settlement feeds {3}-{4:02d}, and it is still open and unsettled for this item.").format(
					self.item_code, py, pm, year, month),
				title=_("Settle the Previous Month First"),
			)

	def close_period(self, *, year, month, sc, source, entry_date=None, ref=None,
			es_qty_override=None, out_qty_override=None, settlement_run=None):
		self._assert_prior_fy_closed(year)
		assert_month_settleable(self.company, year, month)
		self._assert_previous_settled(year, month)
		self._lock_for_settlement(year, month)
		if self.is_period_locked(year, month):
			raise PeriodLockedError(
				_("{0} {1}-{2:02d} is already settled (a concurrent settlement completed first).").format(
					self.item_code, year, month
				)
			)
		# DR-50: a cost change that switches at this period's end revalues the
		# closing stock on its last day; it must be on the books before the
		# period settles (after settlement nothing more can be dated in it)
		from periodic_valuation.periodic_standard_cost.doctype.item_standard_cost_version.item_standard_cost_version import (
			materialize_period_end_revaluations,
		)

		materialize_period_end_revaluations(self.company, self.item_code, self.warehouse, year, month)
		before = now_datetime()
		if self.view == "MTD":
			beg_qty = self.beg_qty_mtd(year, month)
			in_qty = self.in_qty_mtd(year, month)
			beg_value = r2(sc * beg_qty)
			in_value = r2(sc * in_qty)
			end_qty = self.end_qty_mtd(year, month)
			out_qty = -self.out_qty_mtd(year, month)
		else:
			beg_qty = self.beg_qty_ytd(year)
			in_qty = self.in_qty_ytd(year, month)
			beg_value = r2(self.beg_value_ytd(year))
			in_value = r2(self.in_value_ytd(year, month))
			end_qty = self.end_qty_ytd(year, month)
			out_qty = -self.out_qty_ytd(year, month)

		ppv = self.pool_ppv(year, month)
		rev = self.pool_rev(year, month)
		var = ppv + rev
		if es_qty_override is not None:
			end_qty = es_qty_override
		if out_qty_override is not None:
			out_qty = out_qty_override
		denom = beg_qty + in_qty
		if denom <= 0:
			frappe.throw(
				_("Nothing to settle for {0} {1}-{2:02d}: no quantity basis this period; the pool stays open.").format(
					self.item_code, year, month
				)
			)
		# RAW proportional split always (year-transfer workbook, DR-30): when
		# ending qty exceeds the base the inventory share exceeds the pool and
		# the consumption share goes NEGATIVE - they still sum to the pool
		# because end + out = base. The old all-to-consumption/all-to-inventory
		# clamps only ever fired in exactly these cases and contradicted the
		# workbook (Jan: es 6559.5611 / out -218.652 on a 6340.91 pool).
		# DR-50: a revaluation made at a cost switch restates the stock on hand
		# at the switch, so it is shared only between the units that were
		# still there or came after it (_switch_revaluations); the rest of the
		# pool splits over the whole period
		held, held_es = self._switch_revaluations(year, month, end_qty)
		share = end_qty / denom
		cons_share = out_qty / denom
		es_var = r2((var - held) * share + held_es)
		out_var = r2((var - held) * cons_share + held - held_es)
		# FULL_SETTLE_AT_YEAR_END (DR-16 option, DR-38): December allocates the
		# whole pool to consumption - nothing capitalises, nothing carries into
		# the new year, so no Sett-Rev is posted and the prior year is hard-closed.
		full_settle = month == 12 and (
			get_std_setting(self.company, "year_end_variance_carryforward") == "FULL_SETTLE_AT_YEAR_END"
		)
		if full_settle:
			es_var, out_var, share, cons_share = 0.0, r2(var), 0.0, 1.0
			held_es = 0.0

		frappe.flags[KERNEL_FLAG] = True
		try:
			sett = frappe.get_doc({
				"doctype": "Inventory Period Settlement",
				"company": self.company, "item_code": self.item_code,
				"warehouse": self.warehouse or "",
				"period_year": year, "period_month": month,
				"settlement_view": self.view, "settlement_run": settlement_run,
				"beg_qty": beg_qty, "beg_value_sc": beg_value, "standard_cost": sc,
				"in_qty": in_qty, "in_value_sc": in_value,
				"ppv_pool": r2(ppv), "rev_pool": r2(rev),
				"total_ac": r2(beg_value + in_value + ppv + rev), "variance": r2(var),
				"es_qty": end_qty, "es_var": es_var,
				"ppv_es": r2(ppv * share), "rev_es": r2((rev - held) * share + held_es),
				"out_qty": out_qty, "out_var": out_var,
				"ppv_cons": r2(ppv * cons_share), "rev_cons": r2((rev - held) * cons_share + held - held_es),
				"es_qty_override": es_qty_override,
				**ending_stock_at_actual(end_qty, sc, es_var),
			}).insert(ignore_permissions=True)
		finally:
			frappe.flags[KERNEL_FLAG] = False

		last_day = date(year, month, calendar.monthrange(year, month)[1])
		next_day = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
		ref_str = ref or sett.name

		split = settlement_split(sett)
		sett_event = self.post(trans="Sett", posting_date=last_day, source=source,
			entry_date=entry_date, ref=ref_str, t_sc_override=es_var, post_gl=False, extra=split)
		self._post_gl(sett_event, "Sett", es_var, 0, settlement=sett, posting_date=last_day)
		sett_rev_event = None
		if not full_settle:
			sett_rev_event = self.post(trans="Sett - Rev", posting_date=next_day, source=source,
				entry_date=entry_date, ref=ref_str, t_sc_override=-es_var, post_gl=False,
				extra=settlement_split(sett, carry=True))
			self._post_gl(sett_rev_event, "Sett - Rev", -es_var, 0, settlement=sett,
				posting_date=next_day)

		frappe.db.set_value("Inventory Period Settlement", sett.name,
			{"sett_event": sett_event.name,
			 "sett_rev_event": sett_rev_event.name if sett_rev_event else None},
			update_modified=False)
		self._stamp_ipb_settlement(sett, year, month, sc)
		self._absorb_settlement_value(sett, year, month, es_var)
		# DR-74: the settled period's issue cost is final now - an issue of it
		# reversed in a later period follows (Rev Fut-Re)
		from periodic_valuation.periodic_standard_cost.previous_period_returns import sync_previous_period_returns

		sync_previous_period_returns(self)
		return frappe.get_doc("Inventory Period Settlement", sett.name)

	def _switch_revaluations(self, year, month, end_qty):
		"""The period's switch revaluations and their ending-stock share (DR-50).

		Returns (pool amount, ending-stock portion):
		- Rev End (period-end switch, before the 05/10/2026 amendment) revalued
		  only the closing stock, so it goes wholly to ending stock.
		- Rev Rel (switch at release) revalued the stock on hand at the
		  release; consumption before it was at the old cost and never
		  carried the revaluation. It is shared between ending stock and the
		  consumption after the switch: ending / (ending + consumed since).
		  A release on day 1 gives the whole-month split of Rev Beg; a
		  release with nothing consumed since gives everything to ending
		  stock, as Rev End.
		The late-entry bridges of a release (Rev Rel rows of the same
		version) belong to its amount.

		YTD re-settles the year's cumulative pool every month (pool_rev), so
		a release earlier in the year is still in it: its share counts the
		consumption since the switch across the months to date."""
		months = ("<=", month) if self.view == "YTD" else month
		rows = frappe.get_all(
			"Inventory Valuation Event",
			filters=dict(self._scope_filters(), period_year=year, period_month=months,
				std_trans="Rev Rel"),
			fields=["std_trans", "total_sc", "total_ac", "cost_version", "creation"],
			order_by="creation asc",
		) + frappe.get_all(
			"Inventory Valuation Event",
			filters=dict(self._scope_filters(), period_year=year, period_month=month,
				std_trans="Rev End"),
			fields=["std_trans", "total_sc", "total_ac", "cost_version", "creation"],
		)
		if not rows:
			return 0.0, 0.0
		held = held_es = 0.0
		releases = {}
		for r in rows:
			amount = flt(r.total_ac) - flt(r.total_sc)
			held += amount
			if r.std_trans == "Rev End":
				held_es += amount
			else:
				releases.setdefault(r.cost_version, []).append(r)
		out_events = self.events({"period_year": year, "period_month": months, "out_flag": 1}) \
			if releases else []
		for version, rel in releases.items():
			amount = sum(flt(r.total_ac) - flt(r.total_sc) for r in rel)
			switch_day = getdate(frappe.db.get_value("Item Standard Cost Version", version, "effective_from"))
			consumed_since = -sum(flt(e.qty_adj) for e in out_events
				if e.creation > rel[0].creation and getdate(e.posting_date) >= switch_day)
			basis = end_qty + consumed_since
			held_es += amount * (end_qty / basis if basis else 1.0)
		return held, held_es

	def _absorb_settlement_value(self, sett, year, month, es_var, sign=1):
		"""Sett debits Stock In Hand (es_var) on the period's last day and the
		Sett-Rev credits it back on the next day 1 - mirror both into the period
		balances so GL == movement table holds (B1 audit fix)."""
		if not r2(es_var):
			return
		from periodic_valuation.periodic_moving_average.kernel import (
			ScopeState,
			recompute_closing,
			write_scope_value_sle,
		)
		from periodic_valuation.shared.periods import get_period

		from periodic_valuation.periodic_standard_cost.kernel import _cascade_backdated_ipb

		ny, nm = (year + 1, 1) if month == 12 else (year, month + 1)
		leg_dates = {
			(year, month): date(year, month, calendar.monthrange(year, month)[1]),
			(ny, nm): date(ny, nm, 1),
		}
		for py, pm, amount in ((year, month, sign * es_var), (ny, nm, -sign * es_var)):
			period = get_period(self.company, f"{py}-{pm:02d}-01")
			if not period:
				continue
			scope = ScopeState(self.company, self.item_code, self.physical_warehouse)
			ipb = scope.load(period)
			ipb.reval_value = flt(ipb.reval_value) + r2(amount)
			recompute_closing(ipb)
			if not flt(ipb.period_standard_cost):
				ipb.period_standard_cost = flt(sett.standard_cost)
				ipb.moving_avg_price = flt(sett.standard_cost)
				ipb.resolved_settlement_view = self.view
			_cascade_backdated_ipb(scope, period, 0, r2(amount), source=("Inventory Period Settlement", sett.name))
			if flt(ipb.period_standard_cost):
				ipb.moving_avg_price = flt(ipb.period_standard_cost)
			scope.save(ipb, source=("Inventory Period Settlement", sett.name))
			# ...and mirror the leg into the stock ledger (DR-02): the Sett leg
			# debits Stock In Hand on the last day and the Sett-Rev credits it
			# back on day 1, so without these rows every core stock report is
			# off by es_var between the two dates (and for good under
			# FULL_SETTLE, which posts no reverse leg).
			# (a company-scope item held in several warehouses shares both
			# legs by the settled month's closing quantities, so they net
			# warehouse by warehouse)
			write_scope_value_sle(scope, ipb,
				source=("Inventory Period Settlement", sett.name, None),
				posting_date=leg_dates[(py, pm)], value_delta=r2(amount),
				shares_as_of=leg_dates[(year, month)])

	def _stamp_ipb_settlement(self, sett, year, month, sc):
		"""Reporting snapshot on the scope's Inventory Period Balance row."""
		name = frappe.db.get_value("Inventory Period Balance", {
			"company": self.company, "item_code": self.item_code,
			"warehouse": self.warehouse or "", "period_year": year, "period_month": month,
		})
		if name:
			closing_qty = flt(frappe.db.get_value("Inventory Period Balance", name, "closing_qty"))
			frappe.db.set_value("Inventory Period Balance", name, {
				"ppv_pool": flt(sett.ppv_pool), "rev_pool": flt(sett.rev_pool),
				"settlement": sett.name, "period_standard_cost": flt(sc),
				"resolved_settlement_view": self.view,
				"settlement_inventory_total": r2(sett.es_var),
				"settlement_consumption_total": r2(sett.out_var),
				"closing_reference_value": r2(closing_qty * flt(sc)),
				"actual_value_after_settlement": flt(sett.es_actual_value),
				"actual_unit_cost_after_settlement": flt(sett.es_actual_unit_cost),
			}, update_modified=False)

	# --------------------------------------------------------- sett reverse
	def sett_reverse(self, settlement_name, *, source, entry_date=None):
		sett = frappe.get_doc("Inventory Period Settlement", settlement_name)
		self._lock_for_settlement(sett.period_year, sett.period_month)
		sett.reload()
		if sett.cancelled:
			frappe.throw(_("{0} is already cancelled.").format(settlement_name))
		if not sett.sett_rev_event:
			frappe.throw(
				_("{0} settled December under FULL_SETTLE_AT_YEAR_END: the fiscal year is hard-closed and the settlement cannot be reversed.").format(settlement_name),
				title=_("Fiscal Year Hard-Closed"),
			)
		ent = getdate(entry_date) if entry_date else getdate(frappe.utils.nowdate())
		ty, tm = sett.period_year, sett.period_month
		# DR-08 is a boundary against OLD settlements: reversible while the
		# settlement is the current or immediately-previous month; anything
		# older takes the forward-correction path. The current and previous
		# months are the period machine's OPEN and PREV_OPEN_UNSETTLED months
		# (DR-64/68), not calendar months: a month still open is reversible
		# however long ago it was, a frozen one never is (client ticket
		# TSK-2026-01150, 24/11/2026: September, still PREV_OPEN_UNSETTLED,
		# was refused because the calendar had moved to November). An engine
		# call that states its own entry date, or a month with no period
		# (engine fixtures), keeps the calendar test.
		status = None if entry_date else frappe.db.get_value("Inventory Period",
			{"company": self.company, "period_year": ty, "period_month": tm}, "status")
		if status:
			prev_ok = status in POSTING_ALLOWED_STATES
		else:
			prev_ok = (
				(ty == ent.year and tm in (ent.month, ent.month - 1))
				or (ty == ent.year - 1 and tm == 12 and ent.month == 1)
			)
		if status and not prev_ok:
			frappe.throw(
				_("{0}-{1:02d} is {2}: only a settlement of a month that is still open can be reversed.").format(
					ty, tm, status),
				exc=SettReverseRuleViolation, title=_("Month Closed"),
			)
		if not prev_ok:
			raise SettReverseRuleViolation(
				_(
					"Sett-Reverse may only target the immediately-previous month "
					"(today {0}-{1:02d}, target {2}-{3:02d})."
				).format(ent.year, ent.month, ty, tm)
			)

		last_day = date(ty, tm, calendar.monthrange(ty, tm)[1])
		next_day = date(ty + 1, 1, 1) if tm == 12 else date(ty, tm + 1, 1)

		reverse_event = self.post(trans="Sett - Reverse", posting_date=last_day, source=source,
			entry_date=entry_date, ref=sett.name, t_sc_override=-flt(sett.es_var), post_gl=False,
			extra=settlement_split(sett, sign=-1))
		self._post_gl(reverse_event, "Sett - Reverse", 0, 0, settlement=sett,
			posting_date=last_day)
		rev_reverse_event = self.post(trans="Sett - Rev - Reverse", posting_date=next_day,
			source=source, entry_date=entry_date, ref=sett.name,
			t_sc_override=flt(sett.es_var), post_gl=False, extra=settlement_split(sett, carry=True, sign=-1))
		self._post_gl(rev_reverse_event, "Sett - Rev - Reverse", 0, 0, settlement=sett,
			posting_date=next_day)

		frappe.db.set_value("Inventory Period Settlement", sett.name, {
			"cancelled": 1,
			"reversed_by_events": f"{reverse_event.name},{rev_reverse_event.name}",
		}, update_modified=False)
		# the balance row's Settlement link is the LIVE settlement: a reversed
		# one is history (kept on the cancelled row), so the stamp is cleared
		# and the scope reads as unsettled everywhere (DR-47 / D-035)
		ipb_name = frappe.db.get_value("Inventory Period Balance", {
			"company": self.company, "item_code": self.item_code,
			"warehouse": self.warehouse or "", "period_year": ty, "period_month": tm,
		})
		if ipb_name:
			frappe.db.set_value("Inventory Period Balance", ipb_name, {
				"settlement": None, "settlement_inventory_total": 0, "settlement_consumption_total": 0,
				"actual_value_after_settlement": 0, "actual_unit_cost_after_settlement": 0,
			}, update_modified=False)
		self._absorb_settlement_value(sett, ty, tm, flt(sett.es_var), sign=-1)
		from periodic_valuation.periodic_standard_cost.previous_period_returns import sync_previous_period_returns

		sync_previous_period_returns(self)
		return reverse_event, rev_reverse_event


	# ------------------------------------------------- exact reversal (Phase 4)
	def reverse_event(self, original_name, *, source, posting_date=None, entry_date=None, correct_settled=True,
			share=1.0, before=0.0, upto=None, actual=None):
		"""EXACT_REVERSAL_WITH_REFERENCE (client appendix, reversal matrix).

		Measured entirely from the ORIGINAL event (original SC, original
		variance, original cost version - never current STD). Legally posted:
		- original period still open  -> into the original period
		- original period settled     -> current-dated, and the settled share of
		  it is corrected (correct_settled_consumption) - here, or by a caller
		  that reverses several events of one document together
		  (`correct_settled` off)

		`share` of the event is reversed, `before` of it having been reversed
		by earlier Cancellations (a Cancellation that takes back part of a
		row, D-123 amendment): each total is the rounded figure up to `upto`
		(`before + share`, given from the quantities by the caller) less the
		rounded figure up to `before`, so the parts add up to the event. The
		whole event is share 1, before 0.
		"""
		orig = frappe.get_doc("Inventory Valuation Event", original_name)
		if not before and frappe.db.exists("Inventory Valuation Event",
				{"reversal_of": original_name, "is_cancelled": 0}):
			frappe.throw(_("{0} is already reversed.").format(original_name),
				title=_("Double Reversal Blocked"))
		upto = before + share if upto is None else upto
		if flt(upto, 9) > 1:
			frappe.throw(_("{0} has {1} of its quantity left to reverse, less than this Cancellation takes back.").format(
				original_name, flt(abs(flt(orig.qty_adj)) * (1 - before), 6)), title=_("More Than the Original"))

		def part(amount):
			if share == 1 and not before:
				return flt(amount)
			return flt(flt(amount) * upto, 2) - flt(flt(amount) * before, 2)

		locked = self.is_period_locked(orig.period_year, orig.period_month)
		from periodic_valuation.shared.periods import current_period_day

		pst = posting_date or (current_period_day(self.company) if locked else orig.posting_date)

		mirror = self.post(
			trans=orig.std_trans, posting_date=pst, source=source, entry_date=entry_date,
			ref=orig.name, sc=orig.standard_cost, ac=orig.actual_cost,
			qty_adj_override=-flt(flt(orig.qty_adj) * share, 6),
			t_sc_override=-part(orig.total_sc), t_ac_override=-part(orig.total_ac) if actual is None else -flt(actual),
			cost_version=orig.cost_version, post_gl=False, reversal_of=orig.name,
		)
		# GL: mirror the original's legs with sides swapped, on the reversal
		# date - attribution included, on the reversing row being posted
		from periodic_valuation.shared.event_gl import mirror_legs, post_event_gl

		legs = mirror_legs(original_name, share, "", source, source[2] if len(source) > 2 else None, before=before,
			upto=upto)
		if actual is not None:
			legs = self._restate_actual(legs, flt(actual))
		gl_map = post_event_gl(
			mirror, legs,
			posting_date=pst,
			voucher=(source[0], source[1]), company=self.company,
			remarks=_("Exact reversal of {0}").format(original_name),
		)
		# the period-close gates read each event's inventory effect from
		# value_delta; _post_gl stamps it for ordinary events, this path must too
		stock_acct = self.accounts().stock
		stock_net = sum(flt(g.debit) - flt(g.credit) for g in gl_map if g.account == stock_acct)
		if r2(stock_net):
			frappe.db.set_value("Inventory Valuation Event", mirror.name,
				"value_delta", r2(stock_net), update_modified=False)
			mirror.value_delta = r2(stock_net)

		if locked and correct_settled:
			self.correct_settled_consumption([orig], source, pst, entry_date=entry_date, share=share, before=before,
				upto=upto)
		return mirror

	def _restate_actual(self, legs, actual):
		"""A receipt's part valued by its own row (cancellation.row_value): its
		offset leg carries `actual`, the cent of difference against the
		cumulative part taken by the price variance - stock stays at its
		standard."""
		a = self.accounts()
		legs = [list(leg) for leg in legs]
		offset = [leg for leg in legs if leg[0] not in (a.stock, a.ppv)]
		if not offset:
			return [tuple(leg) for leg in legs]
		main = max(offset, key=lambda leg: abs(flt(leg[1])))
		delta = r2(actual - sum(flt(leg[1]) for leg in offset))
		if delta:
			main[1] = r2(flt(main[1]) + delta)
			ppv = next((leg for leg in legs if leg[0] == a.ppv), None)
			if ppv is None:
				ppv = [a.ppv, 0.0, *main[2:]]
				legs.append(ppv)
			ppv[1] = r2(flt(ppv[1]) - delta)
		return [tuple(leg) for leg in legs]

	def cost_changes_since(self, event):
		"""{(year, month): change a unit} of the standard-cost changes booked
		since `event` that revalued its own month or a later one. A change is
		read off its revaluation rows: Rev Beg, REV In and REV out of one
		version carry the same new and old cost."""
		own = (int(event.period_year), int(event.period_month))
		rows = frappe.get_all("Inventory Valuation Event", filters={**self._scope_filters(),
			"source_doctype": "Item Standard Cost Version", "std_trans": ("in", ("Rev Beg", "REV In", "REV out")),
			"is_cancelled": 0, "creation": (">", event.creation)},
			fields=["source_docname", "period_year", "period_month", "standard_cost", "actual_cost"])
		changes = {}
		for month, change in {((int(r.period_year), int(r.period_month)),
				(r.source_docname, flt(r.standard_cost), flt(r.actual_cost))) for r in rows}:
			if month >= own:
				changes[month] = changes.get(month, 0.0) + change[1] - change[2]
		return changes

	def correct_settled_consumption(self, originals, source, posting_date, entry_date=None, share=1.0, before=0.0,
			upto=None):
		"""A document of a settled month is reversed in a later one: the
		consumption share of the variance its settlement booked (COGS
		Adjustment) was worked out with the document in it.

		The share is worked out again without it, month by month - a month's
		ending-stock share opens the next one's pool - and the difference is
		posted once, on the reversal's date, between COGS Adjustment and the
		current period's price variance, where its settlement shares it (Vivek,
		15/12/2026). Stock is not touched: the settlement's own stock leg came
		back on day 1 of the next month (Sett - Rev). Before, the difference in
		the ending-stock share was posted to the stock account as well
		(Sett - Delta), which neither the period balance nor the stock ledger
		received: a receipt of 10 at 12, standard 10, settled and then cancelled,
		left -20 on the account with nothing in stock.

		MTD: every settled month from the document's on. YTD: the last
		settlement of its fiscal year, once that year is over; within the year
		nothing, as each month's settlement gives the whole pool back and the
		next works it out again.

		A Cancellation that takes back `share` of the document's rows, after
		earlier ones took `before` (D-123 amendment), corrects the difference
		between the share worked out without `before + share` of them and the
		share worked out without `before`: the parts add up to the whole when
		nothing was settled between them. The whole document is share 1."""
		# the row the correction is measured from: the document's movement, or
		# for a document with value and no quantity (an invoice price
		# difference, a landed cost) its value row
		primary = next((e for e in originals if flt(e.qty_adj)), None) or next((e for e in originals
			if (e.ppv_without_sett or e.rev_flag) and flt(flt(e.total_ac) - flt(e.total_sc), 2)), None)
		if not primary:
			return None
		settled = sorted((x for x in self.settlements(live_only=True)
			if (int(primary.period_year), int(primary.period_month)) <= (x.period_year, x.period_month)
			< (getdate(posting_date).year, getdate(posting_date).month)), key=lambda x: (x.period_year, x.period_month))
		if self.view == "YTD":
			year = int(primary.period_year)
			settled = [] if getdate(posting_date).year == year else [x for x in settled if x.period_year == year][-1:]
		if not settled:
			return None
		changes = self.cost_changes_since(primary)
		if share == 1 and not before:
			consumed = self._consumed_without(originals, primary, settled, changes, 1)
		else:
			consumed = r2(self._consumed_without(originals, primary, settled, changes,
				before + share if upto is None else upto))
			if before:
				consumed -= r2(self._consumed_without(originals, primary, settled, changes, before))
		consumed = r2(consumed)
		if not consumed:
			return None
		return self.post(trans="LC", posting_date=posting_date, source=source, entry_date=entry_date,
			ref=settled[0].name, t_sc_override=0, t_ac_override=-consumed, offset_account=self.accounts().cogs_adj,
			extra={"reason_code": "settlement"})

	def _consumed_without(self, originals, primary, settled, changes, f):
		"""What the settlements' consumption shares change by without `f`
		(a share) of `originals`, unrounded."""
		consumed, carried_qty, carried_var = 0.0, 0.0, 0.0
		for sett in settled:
			month = (sett.period_year, sett.period_month)
			covers = (lambda m: m[0] == month[0] and m <= month) if self.view == "YTD" else (lambda m: m == month)
			rows = [e for e in originals if covers((int(e.period_year), int(e.period_month)))]
			d_in = -f * sum(flt(e.qty_adj) for e in rows if e.in_flag)
			d_out = f * sum(flt(e.qty_adj) for e in rows if e.out_flag)
			d_var = carried_var - f * sum(flt(e.total_ac) - flt(e.total_sc) for e in rows
				if e.ppv_without_sett or e.rev_flag)
			# a cost change's revaluation of the units feeds the pool when they
			# came in (REV In) or, for an MTD item, stood in the month's opening
			# (Rev Beg); not when they were issued (REV out)
			own = month == (int(primary.period_year), int(primary.period_month))
			if primary.in_flag or (self.view == "MTD" and not own):
				d_var += f * flt(primary.qty_adj) * sum(change for when, change in changes.items() if covers(when))
			variance = flt(sett.variance) + d_var
			basis = flt(sett.beg_qty) + flt(sett.in_qty) + carried_qty + d_in
			out = flt(sett.out_qty) + d_out
			if self._switch_revaluations(sett.period_year, sett.period_month, flt(sett.es_qty))[0]:
				# a cost that switched at its release (before 06/10/2026) had its
				# revaluation shared by the consumption since the switch, not over
				# the whole month (_switch_revaluations): that month's share is left
				# as settled, as working it out by the month's quantities would
				# correct the difference between the two rules, not the document.
				# The document's variance passes through it to the next month's
				# pool, and the other months are worked out as any other
				share = flt(sett.out_var)
			elif month[1] == 12 and flt(sett.variance) and not flt(sett.es_var) and flt(sett.es_qty):
				share = variance  # FULL_SETTLE_AT_YEAR_END: all to consumption
			else:
				share = r2(variance * out / basis) if basis else 0.0
			consumed += share - flt(sett.out_var)
			carried_var = variance - share - flt(sett.es_var)
			carried_qty += d_in - d_out
		return consumed
