import frappe
from frappe.utils import add_to_date, get_fullname, now_datetime, today

from sales_engine.sourcing import demand, gates, match, price, pull, rank
from sales_engine.sourcing.common import INPUT_STATUS, NotSet, note_error, required, retailer

STEPS = [("pull", pull), ("gates", gates), ("match", match), ("demand", demand), ("price", price), ("rank", rank)]
STEP_NAMES = ["retry", *(step for step, _module in STEPS)]
MANUAL_ROLES = ["Admin", "System Manager"]
MAX_PRODUCTS = 100


def nightly():
	settings = frappe.get_single("Sales Engine Settings")
	fail_dead_runs()
	if not settings.nightly_run:
		return
	required(settings, "run_hour", "run_timeout_s")
	now = now_datetime()
	if now.hour < settings.run_hour:
		return
	if frappe.db.exists("Sourcing Run", {"started": [">=", now.date()], "products_asked": 0}):
		return
	if frappe.db.exists("Sourcing Run", {"status": "Running"}):
		return
	frappe.enqueue("sales_engine.sourcing.run.start", queue="long", timeout=settings.run_timeout_s)


def fail_dead_runs():
	settings = frappe.get_single("Sales Engine Settings")
	required(settings, "run_timeout_s")
	now = now_datetime()
	cutoff = add_to_date(now, seconds=-settings.run_timeout_s)
	for name in frappe.get_all("Sourcing Run", filters={"status": "Running", "started": ["<", cutoff]}, pluck="name"):
		stale = frappe.get_doc("Sourcing Run", name)
		note_error(stale, "The run never finished: its job was stopped or the site went down.")
		stale.status = "Failed"
		stale.finished = now
		stale.save(ignore_permissions=True)
		frappe.db.commit()
		alert(stale, 0)


@frappe.whitelist(methods=["POST"])
def start_now(products):
	frappe.only_for(MANUAL_ROLES)
	return queue(products, frappe.session.user)


def queue(products, started_by):
	products = asked(products)
	refuse_if_running()
	settings = frappe.get_single("Sales Engine Settings")
	required(settings, "run_timeout_s")
	frappe.enqueue("sales_engine.sourcing.run.start", queue="long", timeout=settings.run_timeout_s, products=products, started_by=started_by)
	return {"products": products, "queued_at": now_datetime()}


def asked(products):
	try:
		products = int(str(products))
	except ValueError:
		frappe.throw(f"Pick between 1 and {MAX_PRODUCTS} products.")
	if not 1 <= products <= MAX_PRODUCTS:
		frappe.throw(f"Pick between 1 and {MAX_PRODUCTS} products.")
	return products


def refuse_if_running():
	fail_dead_runs()
	if frappe.db.exists("Sourcing Run", {"status": "Running"}):
		frappe.throw("A sourcing run is already running.")


def start(products=None, started_by=None):
	if products is None:
		fail_dead_runs()
		if frappe.db.exists("Sourcing Run", {"status": "Running", "started": [">=", today()]}):
			frappe.throw("A sourcing run is already running today.")
		if frappe.db.exists("Sourcing Run", {"started": [">=", today()], "products_asked": 0}):
			frappe.throw("The nightly sourcing run has already started today.")
	else:
		products = asked(products)
		refuse_if_running()
	run = frappe.get_doc({
		"doctype": "Sourcing Run",
		"status": "Running",
		"started": now_datetime(),
		"summary": "{}",
		"products_asked": products or 0,
		"started_by": started_by,
	}).insert(ignore_permissions=True)
	frappe.db.commit()

	for step, module in [("retry", None), *STEPS]:
		try:
			retry_stopped(run) if module is None else module.run(run)
		except NotSet as error:
			summary = frappe.parse_json(run.summary or "{}")
			summary.setdefault(step, {})["stopped"] = str(error)
			run.summary = frappe.as_json(summary)
		except Exception:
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


@frappe.whitelist()
def latest():
	frappe.only_for(MANUAL_ROLES)
	names = frappe.get_all("Sourcing Run", order_by="creation desc", limit=1, pluck="name")
	if not names:
		return None
	run = frappe.get_doc("Sourcing Run", names[0])
	summary = frappe.parse_json(run.summary or "{}")
	stopped = {step: values["stopped"] for step, values in summary.items() if isinstance(values.get("stopped"), str)}
	errors = (run.errors or "").splitlines()
	return {
		"name": run.name,
		"status": run.status,
		"started": run.started,
		"finished": run.finished,
		"products_asked": run.products_asked,
		"started_by": get_fullname(run.started_by) if run.started_by else None,
		"pulled": summary.get("pull", {}).get("added", 0),
		"shown": summary.get("rank", {}).get("shown", 0),
		"stopped_at": [step for step in STEP_NAMES if step in stopped or any(line.startswith(f"{step}: ") for line in errors)],
		"stopped": stopped,
		"errors": run.errors or "",
	}


def retry_stopped(run):
	names = frappe.get_all("Sourcing Candidate", filters={"customer": retailer(), "status": "Stopped", "retry": 1}, pluck="name")
	for name in names:
		candidate = frappe.get_doc("Sourcing Candidate", name)
		step = candidate.stopped_step
		if step == "gates":
			frappe.db.savepoint("sourcing_candidate")
			try:
				pull.refresh(candidate)
			except Exception:
				frappe.db.rollback(save_point="sourcing_candidate")
				note_error(run, f"retry: product {candidate.offer_id}: {frappe.get_traceback()}")
				continue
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
