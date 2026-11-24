import frappe
from alaiy_os_connector_keepa.keepa.product import get_products

from sales_engine.sourcing.common import check, count, required, retailer, stop

NEW_PRICE, BSR, NEW_OFFERS, RATING, REVIEWS = 1, 3, 11, 16, 17


def figure(value, scale=1):
	if value is None or value < 0:
		return None
	return value / scale if scale != 1 else value


def read(product):
	current = (product.get("stats") or {}).get("current") or []

	def at(index):
		return current[index] if index < len(current) else None

	monthly = product.get("monthlySold")
	return {
		"bsr": figure(at(BSR)),
		"monthly_sold": monthly if monthly is not None and monthly >= 0 else None,
		"rating": figure(at(RATING), 10),
		"reviews": figure(at(REVIEWS)),
		"offers": figure(at(NEW_OFFERS)),
		"lowest_new": figure(at(NEW_PRICE), 100),
	}


def lane(figures, gates):
	sold, offers = figures.get("monthly_sold"), figures.get("offers")
	if sold is not None and sold >= gates.proven_monthly_sold:
		return "proven"
	if sold and offers is not None and offers < gates.underserved_max_offers:
		return "under-served"
	return "other"


def run(run):
	gates = frappe.get_single("Sourcing Gates")
	required(gates, "min_monthly_sold", "max_bsr", "proven_monthly_sold", "underserved_max_offers")
	names = frappe.get_all(
		"Sourcing Candidate",
		filters={"customer": retailer(), "status": "Matched"},
		order_by="creation asc",
		pluck="name",
	)
	candidates = [frappe.get_doc("Sourcing Candidate", name) for name in names]
	asins = list(dict.fromkeys(row.asin for candidate in candidates for row in candidate.variants if row.passed and row.asin))
	products = get_products(asins) if asins else {}
	run.keepa_asins = (run.keepa_asins or 0) + len(asins)

	for candidate in candidates:
		failures = []
		for row in candidate.variants:
			if not row.passed:
				continue
			figures = read(products.get(row.asin) or {})
			row.update(figures)
			row.lane = lane(figures, gates)
			if figures["monthly_sold"] is None or figures["bsr"] is None:
				missing = [name for name, key in (("monthly sold", "monthly_sold"), ("BSR", "bsr")) if figures[key] is None]
				result, reason = "not enough data", "not enough data: " + ", ".join(missing)
			elif figures["monthly_sold"] < gates.min_monthly_sold:
				result, reason = "fail", f"{figures['monthly_sold']} sold a month is below {gates.min_monthly_sold}"
			elif figures["bsr"] > gates.max_bsr:
				result, reason = "fail", f"BSR {figures['bsr']} is above {gates.max_bsr}"
			else:
				result, reason = "pass", f"{figures['monthly_sold']} sold a month, BSR {figures['bsr']}, {row.lane}"
			check(candidate, "demand", "Demand", result, reason, row.variant_id)
			if result != "pass":
				row.passed = 0
				failures.append((result, f"{row.variant_id}: {reason}"))

		if any(row.passed for row in candidate.variants):
			candidate.status = "Demand checked"
			count(run, "demand", "checked")
		else:
			stop(candidate, "demand", "; ".join(reason for _, reason in failures), retry=all(result == "not enough data" for result, _ in failures))
			count(run, "demand", "stopped")
		candidate.last_run = run.name
		candidate.save(ignore_permissions=True)
		frappe.db.commit()
