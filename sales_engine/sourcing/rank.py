import frappe

from sales_engine.sourcing.common import count, required, retailer


def run(run):
	settings = frappe.get_single("Sales Engine Settings")
	required(settings, "shown_per_night")
	names = frappe.get_all("Sourcing Candidate", filters={"customer": retailer(), "status": "Priced"}, pluck="name")
	candidates = [frappe.get_doc("Sourcing Candidate", name) for name in names]
	for candidate in candidates:
		candidate.score = sum((row.monthly_sold or 0) * (row.gross_margin_pct or 0) for row in candidate.variants if row.passed)
	candidates.sort(key=lambda candidate: candidate.score, reverse=True)

	for position, candidate in enumerate(candidates, start=1):
		if position <= settings.shown_per_night:
			candidate.status = "Shown"
			candidate.rank = position
			candidate.last_run = run.name
			count(run, "rank", "shown")
		else:
			count(run, "rank", "waiting")
		candidate.save(ignore_permissions=True)
		frappe.db.commit()
