import frappe

from sales_engine.sourcing.approve import discard_drafts
from sales_engine.sourcing.gates import OK
from sales_engine.sourcing.common import missing

CLEARED = ["design", "asin", "similar_asin", "asin_attributes", "asin_image", "product_type", "pair_reason", "lane", "offer", "cost_lines"]
ZEROED = ["buy_box", "lowest_new", "offers", "bsr", "monthly_sold", "rating", "reviews", "landed_cost", "gst_rate", "amazon_fees", "launch_price", "gross_margin", "gross_margin_pct", "net_margin", "net_margin_pct"]
EMPTY_SETTINGS = {"match_max_designs": 20, "match_phrases": 3, "phrase_model": "claude-haiku-5-5", "phrase_max_tokens": 1000}


def execute():
	settings()
	rematch()


def settings():
	frappe.db.set_single_value("Sales Engine Settings", {"match_results": 10, "match_max_images": 31})
	for field, value in EMPTY_SETTINGS.items():
		if not frappe.db.get_single_value("Sales Engine Settings", field):
			frappe.db.set_single_value("Sales Engine Settings", field, value)
	frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")


def rematch():
	names = frappe.get_all("Sourcing Candidate", filters={"status": "Shown"}, pluck="name")
	names += frappe.get_all("Sourcing Candidate", filters={"status": "Stopped", "stopped_step": ["in", ["match", "demand", "price"]]}, pluck="name")
	for name in names:
		candidate = frappe.get_doc("Sourcing Candidate", name)
		discard_drafts(candidate.variants)
		failed_gates = {c.variant_id for c in candidate.checks if c.step == "gates" and c.result not in OK and c.variant_id}
		candidate.checks = [c for c in candidate.checks if c.step == "gates"]
		candidate.matches = []
		candidate.designs = []
		for row in candidate.variants:
			row.update({field: None for field in CLEARED})
			row.update({field: 0 for field in ZEROED})
			row.missing = frappe.as_json(sorted(missing(row) - set(ZEROED)))
			row.passed = 0 if row.variant_id in failed_gates else 1
		candidate.update({
			"status": "Shortlisted",
			"stop_reason": None,
			"stopped_step": None,
			"retry": 0,
			"score": 0,
			"rank": 0,
			"listing_status": None,
			"listing_error": None,
			"new_listing": 0,
			"parent_asin": None,
			"family_reason": None,
		})
		candidate.save(ignore_permissions=True)
