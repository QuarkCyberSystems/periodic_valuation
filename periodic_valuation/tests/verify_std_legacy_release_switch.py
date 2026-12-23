"""Cost versions released under the rules before 06/10/2026 (DR-50, replaced
by DR-55): they stay as posted and the code that carries them still posts GL.
Run:
bench --site <site> execute periodic_valuation.tests.verify_std_legacy_release_switch.run

No release makes such a version any more. The suite makes one as the deployed
sites got theirs: a version left waiting for its period-end switch, re-stamped
by the DR-50 migration to switch on its release day D. The earlier cost prices
the days before D, the new one D onwards, and the stock on hand at D is
revalued once (Rev Rel).

  1  the re-stamp: the version switches on D, its Rev Rel is on hand x change,
     a movement entered after its release and before the re-stamp is revalued
     with the stock; the outcome names it (R026, R038)
  2  cancelling a receipt that was on hand at D gives its revaluation back
     once: the item's stock value returns to what the rest is worth (R012) -
     dated today, dated before D, or dated in the previous open month; and
     cancelling an issue made before D brings its units back at the new cost
  3  ...also for the receipt entered between the release and the re-stamp: the
     give-back is keyed on when the revaluation was booked (R039)
  4  a late receipt dated before D carries its own bridge; its cancellation
     reverses the bridge and gives nothing back twice (R013), also when dated
     before D; a backdated one from before D, whose companion bridged nothing,
     gives its revaluation back whatever its Cancellation's date
  5  settlement: the release's amount is shared over ending stock and the
     consumption since D (R015); a switch on day 1 settles as the whole-month
     split (R017); nothing consumed since D, all to ending stock (R018)
     A receipt of that month reversed after it is settled leaves the share as
     settled: no correction row; one of a clean month before it is corrected
     for its own month, as if the chain stopped there (R239)
  6  YTD: a switch in the previous month is shared by the consumption since it
     across both months (R020)
  7  FULL_SETTLE December gives the release amount to consumption (R019)
  8  two releases for one month under today's rule: the second measures its
     change from the first (R022)
  9  a Rev End already due posts as its month settles and goes wholly to
     ending stock (R027)
  10 the form: a version still waiting says it switches at period end; the
     earlier version names its successor and its own last day in force (R029)
  11 the migration: the setting moves to "Latest day of the period" (R025); a
     version released in an earlier month switches on the re-stamp day (R036);
     one for a later month goes back to that month's day 1 with nothing posted
     (R037); one whose valid-from month has been frozen since is still
     re-stamped, while a new release into that month is refused (R041); the
     patch prints what it switched, moved back, skipped and failed, and a
     failed one is rolled back with an Error Log (R038)

Savepoint-rolled-back; run on the throwaway site.
"""

import contextlib
import io
import traceback

import frappe
from frappe.utils import add_days, add_months, flt, get_first_day, get_last_day, getdate, nowdate

from periodic_valuation.tests import uat_std_pack as pack

CHECKS = []
SCV = "Item Standard Cost Version"


def check(label, ok, detail=""):
	CHECKS.append((label, bool(ok)))
	print(("PASS " if ok else "FAIL ") + label + (f" - {detail}" if detail and not ok else ""))


def run():
	CHECKS.clear()
	try:
		# D needs earlier days in its month for the movements before the switch
		real = getdate(nowdate())
		today = real if real.day >= 4 else add_days(get_first_day(real), -1)
		with _clock(today):
			_run(today)
	except Exception:
		traceback.print_exc()
		raise
	failed = [c for c in CHECKS if not c[1]]
	print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
	if failed:
		raise Exception("STD legacy release-switch failures: " + "; ".join(c[0] for c in failed))


@contextlib.contextmanager
def _clock(day):
	original = frappe.utils.nowdate
	frappe.utils.nowdate = lambda: str(day)
	try:
		yield
	finally:
		frappe.utils.nowdate = original


def _events(source):
	return frappe.get_all("Inventory Valuation Event", filters={"source_docname": source, "is_cancelled": 0},
		fields=["std_trans", "total_sc", "posting_date", "standard_cost", "cost_version"], order_by="creation")


def _amounts(source):
	return sorted((e.std_trans, flt(e.total_sc)) for e in _events(source))


def _value(item):
	return flt(frappe.db.sql("""SELECT COALESCE(SUM(value_delta), 0) FROM `tabInventory Valuation Event`
		WHERE company = %s AND item_code = %s AND is_cancelled = 0""", (pack.COMPANY, item))[0][0], 2)


def _sc(item, day):
	from periodic_valuation.periodic_standard_cost.engine import get_active_standard_cost

	return flt(get_active_standard_cost(pack.COMPANY, item, None, day).standard_cost)


def _cost_as_before(item, month, cost):
	"""The item's cost for `month` as it stood before 06/10/2026: released
	then, with no inherited version per open month (DR-65) and no closed
	window (DR-63) - both came later."""
	version = pack.scv_release(item, month.year, month.month, cost)
	frappe.db.set_value(SCV, {"item_code": item, "source_type": "INHERITED"}, "status", "SUPERSEDED",
		update_modified=False)
	frappe.db.set_value(SCV, version.name, {"effective_to": None,
		"released_on": f"{month.year}-{month.month:02d}-01 00:00:00"}, update_modified=False)


def _pending(item, cost, valid, released_on, switch_day):
	"""A version as a site held it before the migration: released under "Last
	day of the period", waiting for the end of the month `switch_day` ends."""
	prior = frappe.get_all(SCV, filters={"item_code": item, "company": pack.COMPANY, "status": "RELEASED"},
		pluck="name", order_by="released_on desc", limit=1)[0]
	doc = frappe.get_doc({"doctype": SCV, "company": pack.COMPANY, "item_code": item, "valid_from_year": valid.year,
		"valid_from_month": valid.month, "standard_cost": cost, "source_type": "MANUAL_OVERRIDE"})
	doc.insert(ignore_permissions=True)
	after = add_days(switch_day, 1)
	frappe.db.set_value(SCV, doc.name, {"status": "RELEASED", "switch_at_period_end": 1, "revaluation_posted": 0,
		"price_from_year": after.year, "price_from_month": after.month, "revaluation_date": switch_day,
		"effective_from": after, "released_on": released_on, "supersedes_version": prior}, update_modified=False)
	return doc


def _restamp():
	from periodic_valuation.periodic_standard_cost.doctype.item_standard_cost_version.item_standard_cost_version import (
		restamp_period_end_switches,
	)

	return restamp_period_end_switches()


def _switched(item, cost, day):
	"""A legacy version switched at its release on `day`, through the migration."""
	doc = _pending(item, cost, day, f"{day} 00:00:01", get_last_day(day))
	with _clock(day):
		_restamp()
	doc.reload()
	return doc


def _cancel(doctype, name, on=None):
	from periodic_valuation.periodic_moving_average.cancellation import make_cancellation

	doc = frappe.get_doc(doctype, make_cancellation(doctype, name))
	if on:
		doc.posting_date, doc.set_posting_time = str(on), 1
		doc.save(ignore_permissions=True)
	doc.submit()
	return doc


def _settle(item, day):
	from periodic_valuation.periodic_standard_cost.engine import StdEngine

	period = frappe.db.get_value("Inventory Period", {"company": pack.COMPANY, "period_year": day.year,
		"period_month": day.month})
	return StdEngine(pack.COMPANY, item).close_period(year=day.year, month=day.month,
		sc=_sc(item, get_last_day(day)), source=("Inventory Period", period))


def _close(a, b):
	return abs(flt(a) - flt(b)) < 0.01


def _run(today):
	day1, last = get_first_day(today), get_last_day(today)
	early, prev, nxt = add_days(day1, 1), get_first_day(add_months(day1, -1)), add_days(last, 1)
	from periodic_valuation.periodic_standard_cost.engine import StdEngine

	frappe.db.savepoint("std_legacy_switch")
	try:
		wh, _wh2 = pack.ensure_company()
		# periods another suite committed must not compete with this one's
		for name in frappe.get_all("Inventory Period", filters={"company": pack.COMPANY,
				"status": ("in", ("OPEN", "PREV_OPEN_UNSETTLED"))}, pluck="name"):
			frappe.db.set_value("Inventory Period", name, "status", "SETTLED_FROZEN", update_modified=False)
		pack.make_period(prev.year, prev.month, "PREV_OPEN_UNSETTLED")
		pack.make_period(today.year, today.month, "OPEN")
		frappe.db.set_value("Periodic Standard Cost Settings", {"company": pack.COMPANY}, "revaluation_posting_date",
			"Latest day of the period")

		def item(code, cost, view="MTD"):
			name = pack.std_item("_STD-LEGACY-" + code, view=view)
			_cost_as_before(name, prev, cost)
			return name

		_posting(today, wh, item, early, prev)
		_cancelled_before_the_switch(today, wh, item, early, prev)
		later = _before_settlement(today, wh, item, day1, early, prev, last)
		_form_and_migration(today, wh, item, early, prev, last, nxt)

		# a receipt on hand at a switch, its month settled below, cancelled after
		h = item("SETTLED", 10)
		kept = pack.make_pr(h, wh, 20, 11, posting_date=str(early))
		pack.make_pr(h, wh, 60, 11, posting_date=str(early))
		_switched(h, 12, today)
		pack.make_dn(h, wh, 30, posting_date=str(today))

		# 5b (R239): a receipt of a clean month before the switch's month, both settled, reversed later. The
		# clean month's share is worked out again; the switch's month keeps the share it was settled with and
		# passes the difference on: the same row as when only the clean month had been settled
		g = item("CLEAN-THEN-SWITCH", 10)
		clean = pack.make_pr(g, wh, 40, 11, posting_date=str(add_days(prev, 2)))
		pack.make_pr(g, wh, 60, 10, posting_date=str(add_days(prev, 2)))
		pack.make_dn(g, wh, 50, posting_date=str(add_days(prev, 3)))
		_settle(g, prev)
		_switched(g, 12, today)
		pack.make_dn(g, wh, 10, posting_date=str(today))
		g_engine = StdEngine(pack.COMPANY, g)
		# every row the receipt posted, as the kernel's Cancellation hands them (a receipt of the previous open
		# month reads REC (BD))
		g_rows = frappe.get_all("Inventory Valuation Event", filters={"source_docname": clean.name, "item_code": g,
			"is_cancelled": 0}, fields=["*"], order_by="creation")
		g_source = ("Purchase Receipt", clean.name, g_rows[0].source_detail_name)
		frappe.db.savepoint("legacy_clean_only")
		alone = g_engine.correct_settled_consumption(g_rows, g_source, today)
		alone = flt(alone.total_ac) if alone else None
		frappe.db.rollback(save_point="legacy_clean_only")

		# the period machine rolls once; the current month is then settled
		pack.open_month_after(today)
		for settle in later:
			settle()
		settled = _settle(h, today)
		g_settled = _settle(g, today)
		both = g_engine.correct_settled_consumption(g_rows, g_source, nxt)
		check("5b: a receipt of a clean month before the switch's month: that month is corrected and the switch's month keeps its "
			"share - the same row as with the clean month alone (R239)",
			alone and both and _close(flt(both.total_ac), alone)
			and flt(g_engine._switch_revaluations(today.year, today.month, flt(g_settled.es_qty))[0]),
			f"alone {alone} both {both and both.total_ac}")
		engine = StdEngine(pack.COMPANY, h)
		received = frappe.get_doc("Inventory Valuation Event", {"source_docname": kept.name, "std_trans": "Rec"})
		row = engine.correct_settled_consumption([received], ("Purchase Receipt", kept.name, received.source_detail_name), nxt)
		check("5: a receipt of the settled month reversed later corrects nothing: the 160 stays shared by the switch's rule",
			row is None and flt(engine._switch_revaluations(today.year, today.month, flt(settled.es_qty))[0]) == -160, row)
		_december(today, wh)
	finally:
		frappe.db.rollback(save_point="std_legacy_switch")


def _posting(today, wh, item, early, prev):
	# ---- 1, 2, 3 ------------------------------------------------------------------
	b = item("B", 10)
	pr_old = pack.make_pr(b, wh, 50, 10, posting_date=str(early))
	waiting = _pending(b, 12, today, f"{today} 00:00:01", get_last_day(today))
	pr_between = pack.make_pr(b, wh, 4, 10, posting_date=str(today))  # after the release, before the re-stamp
	outcome = _restamp()
	waiting.reload()
	check("1: the re-stamp reports the version and it switches on its release day",
		waiting.name in outcome["restamped"] and waiting.switch_on_release and not waiting.switch_at_period_end
		and getdate(waiting.effective_from) == today and _sc(b, early) == 10 and _sc(b, today) == 12,
		(outcome, waiting.effective_from))
	check("1: one Rev Rel of 54 x 2 = 108 dated the release day, the item carried at 648",
		[(e.std_trans, flt(e.total_sc), getdate(e.posting_date)) for e in _events(waiting.name)]
		== [("Rev Rel", 108.0, today)] and _value(b) == 648, (_events(waiting.name), _value(b)))

	_cancel("Purchase Receipt", pr_between.name)
	check("3: cancelling the receipt entered before the re-stamp leaves 50 at 12 = 600", _value(b) == 600, _value(b))
	cx = _cancel("Purchase Receipt", pr_old.name)
	check("2: cancelling the receipt of 50 on hand at the switch gives its 100 back once: stock value 0",
		_value(b) == 0, (_value(b), _amounts(cx.name)))

	for n, (label, received, cancelled_on) in enumerate((("dated before the switch", early, add_days(early, 1)),
			("of the previous month, dated in that month", add_days(prev, 1), add_days(prev, 2)),
			("of the previous month, dated today", add_days(prev, 1), today))):
		v = item(f"V{n}", 10)
		pr = pack.make_pr(v, wh, 20, 10, posting_date=str(received))
		pack.make_pr(v, wh, 30, 10, posting_date=str(received))
		_switched(v, 12, today)
		cx = _cancel("Purchase Receipt", pr.name, on=cancelled_on)
		check(f"2: cancelling a receipt {label}: the other 30 stay at 12 = 360", _value(v) == 360,
			(_value(v), _amounts(cx.name)))

	w = item("W", 10)
	pack.make_pr(w, wh, 20, 10, posting_date=str(early))
	dn = pack.make_dn(w, wh, 5, posting_date=str(early))
	_switched(w, 12, today)
	cx = _cancel("Delivery Note", dn.name)
	check("2: cancelling an issue of 5 made before the switch: 20 at 12 = 240", _value(w) == 240,
		(_value(w), _amounts(cx.name)))

	# ---- 4 ------------------------------------------------------------------------
	late = pack.make_pr(b, wh, 7, 10, posting_date=str(early))
	check("4: a late receipt before the switch posts at 10 and bridges 7 x 2 = 14",
		_amounts(late.name) == [("Rec", 70.0), ("Rev Rel", 14.0)] and _value(b) == 84, (_amounts(late.name), _value(b)))
	cx = _cancel("Purchase Receipt", late.name)
	check("4: its cancellation reverses the receipt and the bridge, nothing more: stock value 0",
		_value(b) == 0 and flt(sum(a for _t, a in _amounts(cx.name)), 2) == -84, (_value(b), _amounts(cx.name)))


def _cancelled_before_the_switch(today, wh, item, early, prev):
	"""4: documents that carry a bridge or a companion of their own, cancelled on a date before D."""
	settings = {"company": pack.COMPANY}
	for option in ("Latest day of the period", "First day of the period"):
		frappe.db.set_value("Periodic Standard Cost Settings", settings, "revaluation_posting_date", option)
		n = option[0]
		late = item(f"K{n}", 10)
		pack.make_pr(late, wh, 30, 10, posting_date=str(early))
		_switched(late, 12, today)
		pr = pack.make_pr(late, wh, 20, 10, posting_date=str(early))
		cx = _cancel("Purchase Receipt", pr.name, on=add_days(early, 1))
		check(f"4: {option[:6].strip()} day - a late receipt cancelled on a date before the switch: the other 30 stay at 360",
			_value(late) == 360, (_value(late), _amounts(cx.name)))
		for where, on in (("today", today), ("in the previous month", add_days(prev, 3))):
			back = item(f"L{n}{where[0]}", 10)
			pack.make_pr(back, wh, 30, 10, posting_date=str(early))
			pr = pack.make_pr(back, wh, 20, 10, posting_date=str(add_days(prev, 2)))   # before the switch: a zero companion
			_switched(back, 12, today)
			cx = _cancel("Purchase Receipt", pr.name, on=on)
			check(f"4: {option[:6].strip()} day - a backdated receipt from before the switch, cancelled {where}: 360",
				_value(back) == 360, (_value(back), _amounts(cx.name)))
	frappe.db.set_value("Periodic Standard Cost Settings", settings, "revaluation_posting_date", "Latest day of the period")


def _before_settlement(today, wh, item, day1, early, prev, last):
	"""Post the cases settled after the roll; returns their settlement checks."""
	later = []

	# ---- 5 ------------------------------------------------------------------------
	a = item("A", 70)
	pack.make_pr(a, wh, 150, 70, posting_date=str(day1))
	pack.make_dn(a, wh, 40, posting_date=str(early))        # before the switch: at 70
	_switched(a, 90, today)                                  # 110 on hand x 20 = 2,200
	pack.make_pr(a, wh, 5, 70, posting_date=str(early))     # late: bridges +100
	pack.make_dn(a, wh, 3, posting_date=str(early))         # late: bridges -60
	pack.make_dn(a, wh, 20, posting_date=str(today))        # after the switch
	check("5: setup - 92 on hand carried at 90", _value(a) == 92 * 90, _value(a))

	def settle_a():
		s = _settle(a, today)
		check("5: the release's 2,240 is shared over ending stock and the consumption since it, 92 / 112",
			flt(s.rev_pool) == -2240 and _close(s.rev_es, -2240 * 92 / 112) and _close(s.rev_es + s.rev_cons, -2240),
			(s.rev_pool, s.rev_es, s.rev_cons))

	m = item("M", 20)
	pack.make_pr(m, wh, 30, 20, posting_date=str(prev))
	_switched(m, 25, day1)                                   # 30 x 5 = 150 on day 1
	pack.make_pr(m, wh, 10, 25, posting_date=str(today))
	pack.make_dn(m, wh, 15, posting_date=str(today))

	def settle_m():
		_settle(m, prev) if not _locked(m, prev) else None
		s = _settle(m, today)
		check("5: a switch on day 1 settles as the whole-month split, 25 / 40",
			_close(s.rev_es, -150 * 25 / 40), (s.rev_pool, s.rev_es, s.rev_cons))

	c = item("C", 10)
	pack.make_pr(c, wh, 61, 10, posting_date=str(early))
	pack.make_dn(c, wh, 11, posting_date=str(early))        # before the switch only
	_switched(c, 12, today)                                  # 50 x 2 = 100

	def settle_c():
		s = _settle(c, today)
		check("5: with nothing consumed since the switch, all 100 goes to ending stock",
			_close(s.rev_es, -100) and _close(s.rev_cons, 0), (s.rev_pool, s.rev_es, s.rev_cons))

	later += [settle_a, settle_c]

	# ---- 6 ------------------------------------------------------------------------
	if prev.year == today.year:
		i = pack.std_item("_STD-LEGACY-I", view="YTD")
		switch = add_days(prev, 9)
		pack.make_period(today.year, today.month, "SETTLED_FROZEN")
		pack.make_period(prev.year, prev.month, "OPEN")
		with _clock(switch):
			_cost_as_before(i, prev, 40)
			pack.make_pr(i, wh, 100, 40, posting_date=str(add_days(prev, 1)))
			pack.make_dn(i, wh, 10, posting_date=str(add_days(prev, 2)))
			version = _switched(i, 50, switch)               # 90 x 10 = 900
			pack.make_dn(i, wh, 20, posting_date=str(switch))
		pack.make_period(prev.year, prev.month, "PREV_OPEN_UNSETTLED")
		pack.make_period(today.year, today.month, "OPEN")
		check("6: setup - the switch revalues the 90 on hand by 900", _amounts(version.name) == [("Rev Rel", 900.0)],
			_amounts(version.name))
		_settle(i, prev)
		pack.make_dn(i, wh, 30, posting_date=str(today))

		def settle_i():
			s = _settle(i, today)
			check("6: YTD - the current month shares it by the consumption since the switch, 40 / 90",
				_close(s.rev_es, -900 * 40 / 90), (s.rev_pool, s.rev_es, s.rev_cons))

		later.append(settle_i)
	else:
		print("SKIP 6: the previous month is in the prior fiscal year")

	# the day-1 case holds stock of the previous month, settled first
	_settle(m, prev)
	later.append(settle_m)

	# ---- 8 ------------------------------------------------------------------------
	f = item("F", 50)
	pack.make_pr(f, wh, 8, 50, posting_date=str(early))
	first = pack.scv_release(f, today.year, today.month, 55)
	second = pack.scv_release(f, today.year, today.month, 60)
	net = lambda v: flt(sum(amount for _t, amount in _amounts(v.name)), 2)
	check("8: the first release of the month revalues 8 x 5 = 40, the second 8 x 5 from it: 480 at 60",
		(net(first), net(second)) == (40, 40) and _value(f) == 480 and _sc(f, today) == 60,
		(_amounts(first.name), _amounts(second.name), _value(f)))

	# ---- 9 ------------------------------------------------------------------------
	n = item("N", 50)
	pack.make_pr(n, wh, 8, 50, posting_date=str(early))
	pack.make_dn(n, wh, 3, posting_date=str(today))

	def settle_n():
		# still waiting as its month settles: never re-stamped
		ending = _pending(n, 55, today, f"{today} 00:00:01", last)
		s = _settle(n, today)
		ev = [(e.std_trans, flt(e.total_sc), getdate(e.posting_date)) for e in _events(ending.name)]
		check("9: the Rev End of 5 x 5 = 25 posts on the last day as the month settles, all to ending stock",
			ev == [("Rev End", 25.0, last)] and _close(s.rev_es, -25) and _close(s.rev_cons, 0),
			(ev, s.rev_pool, s.rev_es, s.rev_cons))

	later.append(settle_n)
	return later


def _locked(item, day):
	from periodic_valuation.periodic_standard_cost.engine import StdEngine

	return StdEngine(pack.COMPANY, item).is_period_locked(day.year, day.month)


def _form_and_migration(today, wh, item, early, prev, last, nxt):
	from periodic_valuation.patches.v1_0 import switch_cost_changes_at_release
	from periodic_valuation.periodic_standard_cost.doctype.item_standard_cost_version.item_standard_cost_version import (
		ItemStandardCostVersion,
	)

	# ---- 10 -----------------------------------------------------------------------
	g = item("G", 30)
	pack.make_pr(g, wh, 10, 30, posting_date=str(early))
	released_now = _pending(g, 35, today, f"{today} 00:00:01", last)
	form = frappe.get_doc(SCV, released_now.name)
	form.run_method("onload")
	state = form.get_onload("revaluation")
	check("10: a version still waiting says it switches at period end, with its dates",
		state["reason"] == "switch_pending" and not state["posted"] and getdate(state["revaluation_date"]) == last,
		state)
	form = frappe.get_doc(SCV, frappe.db.get_value(SCV, released_now.name, "supersedes_version"))
	form.run_method("onload")
	by = form.get_onload("replaced_by") or {}
	check("10: the earlier version names its successor, in force until the day before the switch",
		by.get("name") == released_now.name and getdate(by.get("in_force_until")) == last, by)

	# ---- 11 -----------------------------------------------------------------------
	p = item("P", 30)
	pack.make_pr(p, wh, 10, 30, posting_date=str(prev))
	last_month = _pending(p, 35, prev, f"{add_days(prev, 9)} 10:00:00", add_days(get_first_day(today), -1))

	h = item("H", 20)
	pack.make_pr(h, wh, 6, 20, posting_date=str(early))
	next_month = _pending(h, 30, nxt, f"{today} 00:00:01", get_last_day(nxt))

	older = get_first_day(add_months(prev, -1))
	pack.make_period(older.year, older.month, "SETTLED_FROZEN")
	r = item("R", 30)
	pack.make_pr(r, wh, 6, 30, posting_date=str(early))
	# released while `older` was open, frozen since
	frappe.db.set_value("Inventory Period", {"company": pack.COMPANY, "period_year": older.year,
		"period_month": older.month}, "status", "PREV_OPEN_UNSETTLED", update_modified=False)
	frozen_since = _pending(r, 34, older, f"{today} 00:00:01", last)
	pack.make_period(older.year, older.month, "SETTLED_FROZEN")

	x = item("X", 40)
	pack.make_pr(x, wh, 5, 40, posting_date=str(early))
	failing = _pending(x, 44, today, f"{today} 00:00:01", last)

	frappe.db.sql("""UPDATE `tabPeriodic Standard Cost Settings` SET revaluation_posting_date = 'Last day of the period'
		WHERE company = %s""", pack.COMPANY)
	errors = frappe.db.count("Error Log", {"method": f"DR-50 re-stamp failed: {failing.name}"})
	original, printed = ItemStandardCostVersion.post_release_revaluation, io.StringIO()

	def fails_for_one(self, old_sc):
		original(self, old_sc)
		if self.name == failing.name:
			raise frappe.ValidationError("the revaluation could not be booked")

	ItemStandardCostVersion.post_release_revaluation = fails_for_one
	try:
		with contextlib.redirect_stdout(printed):
			switch_cost_changes_at_release.execute()
	finally:
		ItemStandardCostVersion.post_release_revaluation = original
	lines = printed.getvalue()
	line = lambda label: next((text for text in lines.splitlines() if label in text), "")
	for doc in (released_now, last_month, next_month, frozen_since, failing):
		doc.reload()

	check("11: the setting moves to Latest day of the period", frappe.db.get_value("Periodic Standard Cost Settings",
		{"company": pack.COMPANY}, "revaluation_posting_date") == "Latest day of the period")
	check("11: the version released today revalues 10 x 5 = 50 today", _amounts(released_now.name) == [("Rev Rel", 50.0)],
		_amounts(released_now.name))
	check("11: one released in the previous month switches on the re-stamp day, 10 x 5 = 50 today",
		last_month.switch_on_release and getdate(last_month.effective_from) == today
		and [(e.std_trans, flt(e.total_sc), getdate(e.posting_date)) for e in _events(last_month.name)]
		== [("Rev Rel", 50.0, today)], (last_month.effective_from, _events(last_month.name)))
	check("11: one for next month goes back to that month's day 1, nothing posted",
		not next_month.switch_on_release and not next_month.switch_at_period_end and not next_month.revaluation_posted
		and getdate(next_month.effective_from) == nxt and not _events(next_month.name)
		and _sc(h, today) == 20, (next_month.effective_from, _events(next_month.name)))
	check("11: one whose valid-from month has been frozen since is re-stamped, 6 x 4 = 24 today",
		frozen_since.switch_on_release and _amounts(frozen_since.name) == [("Rev Rel", 24.0)],
		(frozen_since.effective_from, _amounts(frozen_since.name)))
	frappe.db.savepoint("legacy_frozen")
	refused = ""
	try:
		pack.scv_release(r, older.year, older.month, 36)
	except frappe.ValidationError as e:
		refused = str(e)
		frappe.clear_last_message()
	frappe.db.rollback(save_point="legacy_frozen")
	check("11: a new release into that frozen month is refused", "settled and frozen" in refused, refused)
	check("11: the one that failed is rolled back - still waiting, nothing posted, its error logged",
		failing.switch_at_period_end and not failing.switch_on_release and not failing.revaluation_posted
		and not _events(failing.name) and _value(x) == 200
		and frappe.db.count("Error Log", {"method": f"DR-50 re-stamp failed: {failing.name}"}) == errors + 1,
		(failing.switch_at_period_end, _events(failing.name), _value(x)))
	check("11: the patch prints what it switched, moved back and failed",
		all(d.name in line("switched at release") for d in (released_now, last_month, frozen_since))
		and next_month.name in line("back to a day-1 boundary") and failing.name in line("FAILED"), lines)

	# skipped: the month it would switch in takes no posting
	frappe.db.set_value("Inventory Period", {"company": pack.COMPANY, "period_year": today.year,
		"period_month": today.month}, "status", "SETTLED_FROZEN", update_modified=False)
	outcome = _restamp()
	pack.make_period(today.year, today.month, "OPEN")
	check("11: one whose switch month takes no posting is skipped and stays as it was",
		failing.name in outcome["skipped"] and not _events(failing.name), outcome)
	# not left waiting: the cases settled later must not meet it
	frappe.db.set_value(SCV, failing.name, "status", "SUPERSEDED", update_modified=False)


def _december(today, wh):
	# ---- 7 ------------------------------------------------------------------------
	switch = getdate(f"{today.year - 1}-12-20")
	if not frappe.db.exists("Fiscal Year", {"year_start_date": ("<=", switch), "year_end_date": (">=", switch)}):
		print("SKIP 7: no fiscal year covers last December")
		return
	frappe.db.set_value("Periodic Standard Cost Settings", {"company": pack.COMPANY}, "year_end_variance_carryforward",
		"FULL_SETTLE_AT_YEAR_END")
	for name in frappe.get_all("Inventory Period", filters={"company": pack.COMPANY,
			"status": ("in", ("OPEN", "PREV_OPEN_UNSETTLED"))}, pluck="name"):
		frappe.db.set_value("Inventory Period", name, "status", "SETTLED_FROZEN", update_modified=False)
	pack.make_period(switch.year, 12, "OPEN")
	q = pack.std_item("_STD-LEGACY-Q")
	with _clock(switch):
		_cost_as_before(q, switch, 40)
		pack.make_pr(q, wh, 10, 40, posting_date=f"{switch.year}-12-02")
		version = _switched(q, 44, switch)
		pack.make_dn(q, wh, 4, posting_date=str(switch))
		pack.open_month_after(switch)
		s = _settle(q, switch)
	check("7: FULL_SETTLE December gives the release's 10 x 4 = 40 wholly to consumption",
		_amounts(version.name) == [("Rev Rel", 40.0)] and _close(s.rev_es, 0) and _close(s.rev_cons, -40),
		(_amounts(version.name), s.rev_pool, s.rev_es, s.rev_cons))
