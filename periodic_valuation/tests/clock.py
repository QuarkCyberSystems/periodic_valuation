"""A calendar the suites can rely on.

Most suites build their cases from today: this month and the previous one.
Two kinds of day break that without anything being wrong in the app: in
January the previous month is in the last fiscal year, where a backdated
posting rightly carries other labels ((BY) for (BD)) and the year must be
closed first; and early in a month a case that needs the 13th is in the
future. `steady` runs a suite on the latest day, up to today, on which its
cases hold. The year-end behaviour has its own suite,
verify_std_year_crossing.
"""

import contextlib
import sys
from datetime import datetime, timedelta

from frappe.utils import data, getdate


@contextlib.contextmanager
def at(day):
	"""Run with `day` as today everywhere, in modules that imported the date
	functions by name too. The time of day keeps running."""
	day = getdate(day)
	real_now = data.now_datetime
	shifted = lambda: datetime.combine(day, real_now().time())
	stand_ins = {
		"nowdate": lambda: str(day),
		"today": lambda: str(day),
		"now_datetime": shifted,
		"now": lambda *args, **kwargs: shifted().strftime("%Y-%m-%d %H:%M:%S.%f"),
	}
	originals = {name: getattr(data, name) for name in stand_ins}
	_swap(originals, stand_ins)
	try:
		yield
	finally:
		_swap(stand_ins, originals)  # modules first imported meanwhile included


def _swap(old, new):
	for module in list(sys.modules.values()):
		for name, function in old.items():
			if getattr(module, "__dict__", {}).get(name) is function:
				setattr(module, name, new[name])


@contextlib.contextmanager
def steady(min_day=1, same_year=False):
	"""Today, or the last day of an earlier month when today is before
	`min_day` of its month or, with `same_year`, in January."""
	today = day = getdate()
	while day.day < min_day or (same_year and day.month == 1):
		day = day.replace(day=1) - timedelta(days=1)
	if day == today:
		yield
		return
	print(f"clock: running as on {day}")
	with at(day):
		yield
