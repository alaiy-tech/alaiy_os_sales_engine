"""What the Listing Agent is doing on a listing request, step by step, as it runs.

A run (draft.run) writes into one savepoint and rolls it back when it fails, so its progress
cannot go into the database as it happens: committing mid-run would end the savepoint and keep
half-written listings. Each step goes to the cache instead, where any request can read it at
once, and the whole record is written to the candidate's `listing_progress` when the run ends,
after the rollback, so a failed run keeps the steps it got through and why it stopped.

	{
		"state": "queued" | "running" | "done" | "failed" | "needs_brand",
		"started": "<when the run started>", "updated": "<last change>", "finished": "<or null>",
		"current": "<key of the step under way, or null>",
		"steps": [{"key", "label", "at", "done", "seconds", "detail": {...}}],
		"error": "<why it stopped, or null>",
	}

Writing progress never stops a run: a cache that can't be reached only loses the live view.
"""

import time

import frappe
from frappe.utils import now_datetime

FIELD = "listing_progress"
# Long enough for any run; the database keeps the final record after that.
TTL_S = 6 * 3600
# The labels the portal shows for each step.
LABELS = {
	"reading": "Reading the supplier's product",
	"photos": "Loading the supplier's photos",
	"claude": "Claude is writing the listing",
	"checking": "Checking Claude's reply",
	"brand": "Choosing the brand",
	"photo_edits": "Cleaning the photos",
	"product_type": "Looking up the Amazon product type",
	"writing": "Writing the listings",
	"approval": "Asking for approval to send",
}


def _key(candidate):
	return f"sales_engine:listing_progress:{candidate}"


def _now():
	return str(now_datetime())


def _cache(candidate, record):
	try:
		frappe.cache.set_value(_key(candidate), record, expires_in_sec=TTL_S)
	except Exception as e:
		# Not the Error Log: writing it touches the cache too, and this must not raise.
		frappe.logger("sales_engine").warning(f"Listing progress not cached for {candidate}: {type(e).__name__}")


def queued(candidate):
	"""The request is waiting for the Listing Agent: written with the request, in its transaction."""
	record = {"state": "queued", "started": None, "updated": _now(), "finished": None, "current": None, "steps": [], "error": None}
	frappe.db.set_value("Sourcing Candidate", candidate, FIELD, frappe.as_json(record), update_modified=False)
	_cache(candidate, record)
	return record


def read(candidate):
	"""The latest progress: the cache while a run goes, else what the last run left on the candidate."""
	if not candidate:
		return None
	try:
		cached = frappe.cache.get_value(_key(candidate), use_local_cache=False)
	except Exception:
		cached = None
	if cached:
		return cached
	stored = frappe.db.get_value("Sourcing Candidate", candidate, FIELD)
	try:
		return frappe.parse_json(stored) if stored else None
	except ValueError:
		return None


class Tracker:
	"""One run's progress. `step` closes the step under way and starts the next; `note` adds to
	the step under way; `finish` closes the run and returns the record to keep."""

	def __init__(self, candidate):
		self.candidate = candidate
		now = _now()
		self.record = {"state": "running", "started": now, "updated": now, "finished": None, "current": None, "steps": [], "error": None}
		self._clock = None
		self._save()

	def _save(self):
		self.record["updated"] = _now()
		_cache(self.candidate, self.record)

	def _close(self):
		steps = self.record["steps"]
		if steps and not steps[-1]["done"]:
			steps[-1]["done"] = _now()
			steps[-1]["seconds"] = round(time.monotonic() - self._clock, 1) if self._clock is not None else None

	def step(self, key, label=None, **detail):
		self._close()
		self.record["steps"].append({"key": key, "label": label or LABELS.get(key, key), "at": _now(), "done": None, "seconds": None, "detail": detail})
		self.record["current"] = key
		self._clock = time.monotonic()
		self._save()

	def note(self, label=None, **detail):
		steps = self.record["steps"]
		if not steps:
			return
		if label:
			steps[-1]["label"] = label
		steps[-1]["detail"].update(detail)
		self._save()

	def elapsed(self):
		return round(time.monotonic() - self._clock, 1) if self._clock is not None else None

	def finish(self, state, error=None):
		self._close()
		self.record.update({"state": state, "current": None, "error": error, "finished": _now()})
		self._save()
		return self.record


class Silent:
	"""No progress kept: for drafts written outside a run (a draft pasted from Claude)."""

	def step(self, *args, **kwargs):
		pass

	def note(self, *args, **kwargs):
		pass

	def elapsed(self):
		return None


def keep(candidate, record):
	"""Write the run's final record to the candidate. Called after the run's rollback."""
	frappe.db.set_value("Sourcing Candidate", candidate, FIELD, frappe.as_json(record), update_modified=False)


@frappe.whitelist(methods=["GET"])
def get(candidate):
	"""The request's status and progress, for a reader of the candidate."""
	frappe.has_permission("Sourcing Candidate", "read", candidate, throw=True)
	return shown(candidate)


def shown(candidate):
	status, error = frappe.db.get_value("Sourcing Candidate", candidate, ["listing_status", "listing_error"]) or (None, None)
	# `now`: the site's time, which the portal counts the step under way from.
	return {"candidate": candidate, "status": status or None, "error": error or None, "progress": read(candidate), "now": _now()}
