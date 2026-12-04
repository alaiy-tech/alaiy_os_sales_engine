import frappe
from frappe.utils import add_to_date, get_datetime, get_fullname, now_datetime, today

from sales_engine.sourcing import demand, gates, match, price, pull, rank
from sales_engine.sourcing.common import INPUT_STATUS, NotSet, advance, count, fail_step, note_error, product_title, recheck_cutoff, required, retailer, save_live, track, working_on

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
		for step, values in frappe.parse_json(stale.progress or "{}").items():
			if values.get("started") and not values.get("finished"):
				track(stale, step, finished=str(now.replace(microsecond=0)), seconds=round((now - get_datetime(values["started"])).total_seconds()))
		stale.current_step = None
		stale.current_product = None
		stale.save(ignore_permissions=True)
		frappe.db.commit()
		alert(stale, 0)


@frappe.whitelist(methods=["POST"])
def start_now(products, exact_match=0, skip_retry=0):
	frappe.only_for(MANUAL_ROLES)
	return queue(products, frappe.session.user, exact_match, skip_retry)


def switch(value):
	if value is None or value == "":
		return 0
	if isinstance(value, str):
		return 0 if value.strip().lower() in ("0", "false", "no") else 1
	return 1 if value else 0


def queue(products, started_by, exact_match=0, skip_retry=0):
	products = asked(products)
	refuse_if_running()
	settings = frappe.get_single("Sales Engine Settings")
	required(settings, "run_timeout_s")
	frappe.enqueue("sales_engine.sourcing.run.start", queue="long", timeout=settings.run_timeout_s, products=products, started_by=started_by, exact_match=switch(exact_match), skip_retry=switch(skip_retry))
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


def start(products=None, started_by=None, exact_match=0, skip_retry=0):
	if products is None:
		fail_dead_runs()
		if frappe.db.exists("Sourcing Run", {"status": "Running", "started": [">=", today()]}):
			frappe.throw("A sourcing run is already running today.")
		if frappe.db.exists("Sourcing Run", {"started": [">=", today()], "products_asked": 0}):
			frappe.throw("The nightly sourcing run has already started today.")
	else:
		products = asked(products)
		refuse_if_running()
	exact_match = switch(exact_match)
	run = frappe.get_doc({
		"doctype": "Sourcing Run",
		"status": "Running",
		"started": now_datetime(),
		"summary": "{}",
		"products_asked": products or 0,
		"started_by": started_by,
		"exact_match": 1 if exact_match else 0,
		"skip_retry": switch(skip_retry),
	}).insert(ignore_permissions=True)
	frappe.db.commit()

	for step, module in [("retry", None), *STEPS]:
		started = now_datetime()
		run.current_step = step
		run.current_product = None
		track(run, step, started=str(started.replace(microsecond=0)), finished=None, seconds=None)
		save_live(run)
		frappe.db.commit()
		try:
			if module is None and run.skip_retry:
				track(run, "retry", skipped="retries off")
			elif module is None:
				retry_stopped(run)
			else:
				module.run(run)
		except NotSet as error:
			summary = frappe.parse_json(run.summary or "{}")
			summary.setdefault(step, {})["stopped"] = str(error)
			run.summary = frappe.as_json(summary)
		except Exception:
			fail_step(run, f"{step}: {frappe.get_traceback()}")
		finished = now_datetime()
		track(run, step, finished=str(finished.replace(microsecond=0)), seconds=round((finished - started).total_seconds()))
		run.save(ignore_permissions=True)
		frappe.db.commit()

	shown = frappe.db.count("Sourcing Candidate", {"last_run": run.name, "status": "Shown"})
	# A product that errored was noted on the run and skipped; only a step that stopped as a whole fails the run.
	run.status = "Failed" if run.flags.step_failed else "Done"
	run.finished = now_datetime()
	run.current_step = None
	run.current_product = None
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
	progress = frappe.parse_json(run.progress or "{}")
	for values in progress.values():
		if run.status == "Running" and values.get("started") and not values.get("finished"):
			values["seconds"] = round((now_datetime() - get_datetime(values["started"])).total_seconds())
	return {
		"name": run.name,
		"status": run.status,
		"started": run.started,
		"finished": run.finished,
		"products_asked": run.products_asked,
		"started_by": get_fullname(run.started_by) if run.started_by else None,
		"exact_match": run.exact_match,
		"skip_retry": run.skip_retry,
		"pulled": summary.get("pull", {}).get("added", 0),
		"shown": summary.get("rank", {}).get("shown", 0),
		"stopped_at": [step for step in STEP_NAMES if step in stopped or any(line.startswith(f"{step}: ") for line in errors)],
		"stopped": stopped,
		"errors": run.errors or "",
		"current_step": run.current_step,
		"current_product": run.current_product,
		"progress": progress,
		"counts": {step: {key: value for key, value in values.items() if not isinstance(value, str)} for step, values in summary.items()},
	}


def retry_stopped(run):
	# A product stopped for missing data is checked again only once the recheck window has passed, so the
	# same products are not re-read and re-judged on every run.
	filters = {"customer": retailer(), "status": "Stopped", "retry": 1}
	cutoff = recheck_cutoff()
	if cutoff:
		filters["modified"] = ["<", cutoff]
	names = frappe.get_all("Sourcing Candidate", filters=filters, order_by="modified asc", pluck="name")
	track(run, "retry", total=len(names), done=0)
	for name in names:
		frappe.db.savepoint("sourcing_candidate")
		try:
			retried = retry_one(run, frappe.get_doc("Sourcing Candidate", name))
		except Exception:
			frappe.db.rollback(save_point="sourcing_candidate")
			offer_id = frappe.db.get_value("Sourcing Candidate", name, "offer_id")
			note_error(run, f"retry: product {offer_id}: {frappe.get_traceback()}")
			count(run, "retry", "error")
		else:
			count(run, "retry", "retried" if retried else "unchanged")
		advance(run, "retry")
		frappe.db.commit()


def retry_one(run, candidate):
	working_on(run, candidate.offer_id, product_title(candidate), candidate.variant_count)
	step = candidate.stopped_step
	candidate.last_run = run.name
	if step == "gates":
		before = frappe.parse_json(candidate.product_data or "{}")
		pull.refresh(candidate)
		if frappe.parse_json(candidate.product_data) == before:
			# NayaGlobal still gives the same data, so the gates would stop it for the same reason: keep it
			# stopped and start its recheck window again.
			candidate.save(ignore_permissions=True)
			return False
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
	return True


def alert(run, shown):
	users = frappe.get_all("Has Role", filters={"parenttype": "User", "role": ["in", ["Admin", "System Manager"]]}, pluck="parent")
	recipients = frappe.get_all("User", filters={"name": ["in", users], "enabled": 1, "user_type": "System User"}, pluck="email")
	frappe.sendmail(
		recipients=[email for email in recipients if email],
		subject=f"Sourcing run {run.name}: {run.status}, {shown} shown",
		message=f"<pre>{frappe.utils.escape_html(run.summary or '')}\n\n{frappe.utils.escape_html(run.errors or '')}</pre>",
	)
