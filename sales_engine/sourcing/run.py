import frappe
from frappe.utils import now_datetime, today

from sales_engine.sourcing import demand, gates, match, price, pull, rank
from sales_engine.sourcing.common import INPUT_STATUS, NotSet, note_error, required, retailer

STEPS = [("pull", pull), ("gates", gates), ("match", match), ("demand", demand), ("price", price), ("rank", rank)]


def nightly():
	settings = frappe.get_single("Sales Engine Settings")
	if not settings.nightly_run:
		return
	required(settings, "run_hour")
	if now_datetime().hour != settings.run_hour:
		return
	if frappe.db.exists("Sourcing Run", {"started": [">=", today()]}):
		return
	start()


def start():
	if frappe.db.exists("Sourcing Run", {"status": "Running", "started": [">=", today()]}):
		frappe.throw("A sourcing run is already running today.")
	run = frappe.get_doc({"doctype": "Sourcing Run", "status": "Running", "started": now_datetime(), "summary": "{}"}).insert(ignore_permissions=True)
	frappe.db.commit()

	for step, module in [("retry", None), *STEPS]:
		frappe.db.savepoint("sourcing_step")
		try:
			retry_stopped() if module is None else module.run(run)
		except NotSet as error:
			summary = frappe.parse_json(run.summary or "{}")
			summary.setdefault(step, {})["stopped"] = str(error)
			run.summary = frappe.as_json(summary)
		except Exception:
			frappe.db.rollback(save_point="sourcing_step")
			note_error(run, f"{step}: {frappe.get_traceback()}")
		run.save(ignore_permissions=True)
		frappe.db.commit()

	shown = frappe.db.count("Sourcing Candidate", {"last_run": run.name, "status": "Shown"})
	run.status = "Failed" if run.errors else "Done"
	run.finished = now_datetime()
	run.save(ignore_permissions=True)
	frappe.db.commit()
	if run.errors or not shown:
		alert(run, shown)
	return run.name


def retry_stopped():
	names = frappe.get_all("Sourcing Candidate", filters={"customer": retailer(), "status": "Stopped", "retry": 1}, pluck="name")
	for name in names:
		candidate = frappe.get_doc("Sourcing Candidate", name)
		step = candidate.stopped_step
		dropped = {row.variant_id for row in candidate.checks if row.step == step and row.result != "pass" and row.variant_id}
		for row in candidate.variants:
			if row.variant_id in dropped:
				row.passed = 1
		candidate.checks = [row for row in candidate.checks if row.step != step]
		candidate.status = INPUT_STATUS[step]
		candidate.stop_reason = None
		candidate.stopped_step = None
		candidate.retry = 0
		candidate.save(ignore_permissions=True)
		frappe.db.commit()


def alert(run, shown):
	users = frappe.get_all("Has Role", filters={"parenttype": "User", "role": ["in", ["Admin", "System Manager"]]}, pluck="parent")
	recipients = frappe.get_all("User", filters={"name": ["in", users], "enabled": 1, "user_type": "System User"}, pluck="email")
	frappe.sendmail(
		recipients=[email for email in recipients if email],
		subject=f"Sourcing run {run.name}: {run.status}, {shown} shown",
		message=f"<pre>{frappe.utils.escape_html(run.summary or '')}\n\n{frappe.utils.escape_html(run.errors or '')}</pre>",
	)
