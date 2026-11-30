import frappe

from sales_engine.listing import draft
from sales_engine.sourcing.common import count, missing, required, retailer


def run(run):
	settings = frappe.get_single("Sales Engine Settings")
	required(settings, "shown_per_night")
	names = frappe.get_all("Sourcing Candidate", filters={"customer": retailer(), "status": "Priced"}, pluck="name")
	candidates = [frappe.get_doc("Sourcing Candidate", name) for name in names]
	for candidate in candidates:
		candidate.new_listing = 1 if any(row.passed and row.new_listing for row in candidate.variants) else 0
		candidate.score = sum((row.monthly_sold or 0) * (row.gross_margin_pct or 0) for row in candidate.variants if row.passed)
	candidates.sort(key=lambda candidate: (-candidate.score, best_bsr(candidate)))

	for position, candidate in enumerate(candidates, start=1):
		if position <= settings.shown_per_night:
			candidate.status = "Shown"
			candidate.rank = position
			candidate.last_run = run.name
			count(run, "rank", "shown")
		else:
			count(run, "rank", "waiting")
		candidate.save(ignore_permissions=True)
		if candidate.status == "Shown" and candidate.new_listing and not candidate.listing_status:
			draft.queue(candidate.name)
		frappe.db.commit()


def best_bsr(candidate):
	ranks = [row.bsr for row in candidate.variants if row.passed and row.bsr and "bsr" not in missing(row)]
	return min(ranks) if ranks else float("inf")
