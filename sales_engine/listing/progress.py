# What the Listing Agent is doing on a listing request, step by step, as it runs.
#
# A run (draft.run) writes into one savepoint and rolls it back when it fails, so its progress
# goes to the cache, where any request can read it at once and a rollback can't take it.
# After a run, listing_status, listing_error and listing_runs say how it ended.
#
# 	{
# 		"state": "queued" | "running" | "done" | "failed" | "needs_brand",
# 		"started": "<when the run started>", "updated": "<last change>", "finished": "<or null>",
# 		"current": "<key of the step under way, or null>",
# 		"steps": [{"key", "label", "at", "seconds" (null while under way), "detail": {...}}],
# 		"error": "<why it stopped, or null>",
# 	}

import time

import frappe
from frappe.utils import now_datetime

# Long enough for any run; a finished run's steps are gone after that.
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
	frappe.cache.set_value(_key(candidate), record, expires_in_sec=TTL_S)


def queued(candidate):
	record = {"state": "queued", "started": None, "updated": _now(), "finished": None, "current": None, "steps": [], "error": None}
	_cache(candidate, record)
	return record


def read(candidate):
	return frappe.cache.get_value(_key(candidate), use_local_cache=False)


# One run's progress: `step` closes the step under way and starts the next, `note` adds to the
# step under way, `finish` closes the run.
class Tracker:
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
		if steps and steps[-1]["seconds"] is None:
			steps[-1]["seconds"] = self.elapsed()

	def step(self, key, label=None, **detail):
		self._close()
		self.record["steps"].append({"key": key, "label": label or LABELS.get(key, key), "at": _now(), "seconds": None, "detail": detail})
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


# The request's status and progress, for a reader of the candidate.
@frappe.whitelist(methods=["GET"])
def get(candidate):
	frappe.has_permission("Sourcing Candidate", "read", candidate, throw=True)
	return shown(candidate)


def shown(candidate):
	status, error = frappe.db.get_value("Sourcing Candidate", candidate, ["listing_status", "listing_error"]) or (None, None)
	# `now`: the site's time, which the portal counts the step under way from.
	return {"candidate": candidate, "status": status or None, "error": error or None, "progress": read(candidate), "now": _now()}
