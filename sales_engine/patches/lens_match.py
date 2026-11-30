import frappe

from sales_engine.sourcing.approve import discard_drafts
from sales_engine.sourcing.common import missing
from sales_engine.sourcing.gates import OK

DESIGN = "Sourcing Candidate Design"
CLEARED = ["asin", "similar_asin", "asin_attributes", "asin_image", "product_type", "pair_reason", "lane", "offer", "cost_lines", "new_listing", "evidence_asin", "match_reason"]
ZEROED = ["buy_box", "lowest_new", "offers", "bsr", "monthly_sold", "rating", "reviews", "landed_cost", "gst_rate", "amazon_fees", "launch_price", "gross_margin", "gross_margin_pct", "net_margin", "net_margin_pct"]


def execute():
	settings()
	reset_design_cards()
	if frappe.db.exists("DocType", DESIGN):
		frappe.delete_doc("DocType", DESIGN, ignore_permissions=True, force=True)


def settings():
	if not frappe.db.get_single_value("Sales Engine Settings", "lens_country"):
		frappe.db.set_single_value("Sales Engine Settings", "lens_country", "in")
	if (frappe.db.get_single_value("Sales Engine Settings", "match_max_images") or 0) < 31:
		frappe.db.set_single_value("Sales Engine Settings", "match_max_images", 31)
	frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")


def reset_design_cards():
	if not frappe.db.table_exists(DESIGN):
		return
	for name in frappe.db.sql_list(f"select distinct parent from `tab{DESIGN}`"):
		if not frappe.db.exists("Sourcing Candidate", name):
			continue
		candidate = frappe.get_doc("Sourcing Candidate", name)
		discard_drafts(candidate.variants)
		failed_gates = {c.variant_id for c in candidate.checks if c.step == "gates" and c.result not in OK and c.variant_id}
		candidate.checks = [c for c in candidate.checks if c.step == "gates"]
		candidate.matches = []
		for row in candidate.variants:
			row.update({field: None for field in CLEARED})
			row.update({field: 0 for field in ZEROED})
			row.missing = frappe.as_json(sorted(missing(row) - set(ZEROED)))
			row.passed = 0 if row.variant_id in failed_gates else 1
		candidate.update({
			"status": "Shortlisted", "stop_reason": None, "stopped_step": None, "retry": 0, "score": 0, "rank": 0,
			"listing_status": None, "listing_error": None, "new_listing": 0, "parent_asin": None, "family_reason": None,
		})
		candidate.save(ignore_permissions=True)
