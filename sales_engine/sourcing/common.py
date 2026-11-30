import frappe

INPUT_STATUS = {"gates": "Pulled", "match": "Shortlisted", "demand": "Matched", "price": "Demand checked", "rank": "Priced"}
OUTPUT_STATUS = {"gates": "Shortlisted", "match": "Matched", "demand": "Demand checked", "price": "Priced", "rank": "Shown"}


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


def note_error(run, text):
	run.errors = (run.errors or "") + text + "\n"


def design(candidate, design_id):
	return next((row for row in candidate.designs if row.design == design_id), None)


def gap(candidate, row):
	if not candidate.designs:
		return bool(candidate.new_listing)
	found = design(candidate, row.design) if row.design else None
	return bool(found and found.outcome == "Gap")


def missing(row):
	return set(frappe.parse_json(row.missing or "[]"))


def add_missing(row, names):
	row.missing = frappe.as_json(sorted(missing(row) | set(names)))


def each(run, step, work):
	names = frappe.get_all(
		"Sourcing Candidate",
		filters={"customer": retailer(), "status": INPUT_STATUS[step]},
		order_by="creation asc",
		pluck="name",
	)
	for name in names:
		frappe.db.savepoint("sourcing_candidate")
		candidate = frappe.get_doc("Sourcing Candidate", name)
		try:
			work(candidate)
			candidate.last_run = run.name
			candidate.save(ignore_permissions=True)
		except NotSet:
			frappe.db.rollback(save_point="sourcing_candidate")
			raise
		except Exception as error:
			frappe.db.rollback(save_point="sourcing_candidate")
			candidate = frappe.get_doc("Sourcing Candidate", name)
			stop(candidate, step, str(error) or type(error).__name__, retry=True)
			note_error(run, f"{step}: product {candidate.offer_id}: {frappe.get_traceback()}")
			candidate.last_run = run.name
			candidate.save(ignore_permissions=True)
		count(run, step, candidate.status.lower())
		frappe.db.commit()
