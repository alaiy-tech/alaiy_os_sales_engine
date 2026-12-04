import hashlib
import json

import frappe
from frappe.utils import add_days, now_datetime

INPUT_STATUS = {"gates": "Pulled", "match": "Shortlisted", "demand": "Matched", "price": "Demand checked", "rank": "Priced"}
OUTPUT_STATUS = {"gates": "Shortlisted", "match": "Matched", "demand": "Demand checked", "price": "Priced", "rank": "Shown"}
NO_DATA = "no NayaGlobal data; pulled before live search"


class NotSet(Exception):
	pass


def required(doc, *fields):
	missing = [field for field in fields if doc.get(field) in (None, "")]
	if missing:
		raise NotSet("not set: " + ", ".join(missing))


def retailer():
	settings = frappe.get_single("Sales Engine Settings")
	required(settings, "store_connection")
	customer = frappe.db.get_value("Retailer Channel", {"marketplace": "Amazon", "connection": settings.store_connection}, "customer")
	if not customer:
		frappe.throw(f"No retailer owns the Amazon connection {settings.store_connection}.")
	return customer


def recheck_cutoff():
	"""Products stopped for missing data after this moment are not checked again yet; None checks them every run."""
	days = frappe.utils.cint(frappe.get_single("Sales Engine Settings").recheck_after_days)
	return add_days(now_datetime(), -days) if days > 0 else None


def check(candidate, step, name, result, reason, variant_id=None):
	candidate.append("checks", {"step": step, "check": name, "result": result, "reason": reason, "variant_id": variant_id})


def stop(candidate, step, reason, retry):
	candidate.status = "Stopped"
	candidate.stop_reason = reason
	candidate.stopped_step = step
	candidate.retry = 1 if retry else 0


def count(run, step, key, n=1):
	summary = frappe.parse_json(run.summary or "{}")
	summary.setdefault(step, {})
	summary[step][key] = summary[step].get(key, 0) + n
	run.summary = frappe.as_json(summary)


def most(run, step, key, n):
	summary = frappe.parse_json(run.summary or "{}")
	summary.setdefault(step, {})
	summary[step][key] = max(summary[step].get(key, 0), n)
	run.summary = frappe.as_json(summary)


def track(run, step, **values):
	progress = frappe.parse_json(run.progress or "{}")
	progress.setdefault(step, {}).update(values)
	run.progress = frappe.as_json(progress)


def save_live(run):
	run.db_set({field: run.get(field) for field in ("current_step", "current_product", "progress", "summary")})


def advance(run, step):
	track(run, step, done=frappe.parse_json(run.progress)[step]["done"] + 1)
	save_live(run)


def working_on(run, offer_id, title, variants):
	run.current_product = f"{offer_id} {title[:60]}" if title else offer_id
	run.current_product += f" ({variants} variant{'' if variants == 1 else 's'})"
	save_live(run)
	frappe.db.commit()


def product_title(candidate):
	return frappe.parse_json(candidate.product_data or "{}").get("title")


def note_error(run, text):
	run.errors = (run.errors or "") + text + "\n"


def fail_step(run, text):
	"""Note an error that stopped a whole step. A product's own error only uses note_error: the run skips that
	product and carries on, and only a step failure marks the run Failed."""
	note_error(run, text)
	run.flags.step_failed = True


def gap(candidate, row):
	return bool(row.new_listing)


def missing(row):
	return set(frappe.parse_json(row.missing or "[]"))


def add_missing(row, names):
	row.missing = frappe.as_json(sorted(missing(row) | set(names)))


CACHE_DAYS = 7


def save_cache(name, kind, source, value):
	if frappe.db.exists("Sourcing Cache", name):
		frappe.db.set_value("Sourcing Cache", name, "value", json.dumps(value))
	else:
		frappe.get_doc({"doctype": "Sourcing Cache", "kind": kind, "source": source, "value": json.dumps(value)}).insert(set_name=name, ignore_permissions=True)


def cached(kind, source, compute):
	name = hashlib.sha1(f"{kind}\n{source}".encode()).hexdigest()
	row = frappe.db.get_value("Sourcing Cache", name, ["value", "modified"], as_dict=True)
	if row and row.modified >= add_days(now_datetime(), -CACHE_DAYS):
		return json.loads(row.value)
	value = compute()
	save_cache(name, kind, source, value)
	frappe.flags.sourcing_cache = (frappe.flags.sourcing_cache or []) + [(name, kind, source, value)]
	return value


def keep_cache():
	for entry in frappe.flags.sourcing_cache or []:
		save_cache(*entry)


def each(run, step, work):
	names = frappe.get_all(
		"Sourcing Candidate",
		filters={"customer": retailer(), "status": INPUT_STATUS[step]},
		order_by="creation asc",
		pluck="name",
	)
	track(run, step, total=len(names), done=0)
	for name in names:
		candidate = frappe.get_doc("Sourcing Candidate", name)
		working_on(run, candidate.offer_id, product_title(candidate), candidate.variant_count)
		frappe.db.savepoint("sourcing_candidate")
		frappe.flags.sourcing_cache = []
		try:
			if candidate.product_data:
				work(candidate)
			else:
				stop(candidate, step, NO_DATA, retry=False)
			candidate.last_run = run.name
			candidate.save(ignore_permissions=True)
		except NotSet:
			frappe.db.rollback(save_point="sourcing_candidate")
			keep_cache()
			raise
		except Exception as error:
			frappe.db.rollback(save_point="sourcing_candidate")
			keep_cache()
			note_error(run, f"{step}: product {candidate.offer_id}: {frappe.get_traceback()}")
			candidate = frappe.get_doc("Sourcing Candidate", name)
			stop(candidate, step, str(error) or type(error).__name__, retry=True)
			candidate.last_run = run.name
			frappe.db.savepoint("sourcing_candidate")
			try:
				candidate.save(ignore_permissions=True)
			except Exception:
				frappe.db.rollback(save_point="sourcing_candidate")
				note_error(run, f"{step}: product {candidate.offer_id}: could not be marked stopped: {frappe.get_traceback()}")
		count(run, step, candidate.status.lower())
		advance(run, step)
		frappe.db.commit()
