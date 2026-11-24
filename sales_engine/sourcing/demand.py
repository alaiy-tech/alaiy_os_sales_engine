import frappe
from alaiy_os_connector_keepa.keepa.product import get_products

from sales_engine.sourcing.common import NotSet, add_missing, check, each, required, retailer, stop

NEW_PRICE, BSR, NEW_OFFERS, RATING, REVIEWS = 1, 3, 11, 16, 17
AMAZON_IN = 10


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
	if frappe.utils.cint(frappe.get_single("Keepa Connector Settings").keepa_default_domain) != AMAZON_IN:
		raise NotSet(f"not set: Keepa Connector Settings default marketplace must be Amazon.in ({AMAZON_IN})")
	names = frappe.get_all("Sourcing Candidate", filters={"customer": retailer(), "status": "Matched"}, pluck="name")
	asins = list(dict.fromkeys(
		row.asin for name in names for row in frappe.get_doc("Sourcing Candidate", name).variants if row.passed and row.asin
	))
	products = get_products(asins) if asins else {}
	run.keepa_asins = (run.keepa_asins or 0) + len(asins)
	each(run, "demand", lambda candidate: judge(candidate, products, gates))


def judge(candidate, products, gates):
	failures = []
	for row in candidate.variants:
		if not row.passed:
			continue
		figures = read(products.get(row.asin) or {})
		row.update({key: value or 0 for key, value in figures.items()})
		add_missing(row, [key for key, value in figures.items() if value is None])
		row.lane = lane(figures, gates)
		sold, bsr = figures["monthly_sold"], figures["bsr"]
		absent = [name for name, value in (("monthly sold", sold if gates.require_monthly_sold else 0), ("BSR", bsr)) if value is None]
		if absent:
			result, reason = "not enough data", "not enough data: " + ", ".join(absent)
		elif sold is not None and sold < gates.min_monthly_sold:
			result, reason = "fail", f"{sold} sold a month is below {gates.min_monthly_sold}"
		elif bsr > gates.max_bsr:
			result, reason = "fail", f"BSR {bsr} is above {gates.max_bsr}"
		elif sold is None:
			result, reason = "pass", f"BSR {bsr}, {row.lane}; monthly sold not given: judged on BSR only"
		else:
			result, reason = "pass", f"{sold} sold a month, BSR {bsr}, {row.lane}"
		check(candidate, "demand", "Demand", result, reason, row.variant_id)
		if result != "pass":
			row.passed = 0
			failures.append((result, f"{row.variant_id}: {reason}"))

	if any(row.passed for row in candidate.variants):
		candidate.status = "Demand checked"
	else:
		stop(candidate, "demand", "; ".join(reason for _, reason in failures), retry=all(result == "not enough data" for result, _ in failures))
