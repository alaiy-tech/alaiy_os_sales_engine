import frappe
from alaiy_os_connector_keepa.keepa.product import get_products

from sales_engine.sourcing import match
from sales_engine.sourcing.common import NotSet, add_missing, check, count, each, gap, required, retailer, stop, track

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
	if not run.check_amazon:
		track(run, "demand", skipped=match.SKIPPED)
		return
	gates = frappe.get_single("Sourcing Gates")
	required(gates, "min_monthly_sold", "max_bsr", "proven_monthly_sold", "underserved_max_offers")
	if frappe.utils.cint(frappe.get_single("Keepa Connector Settings").keepa_default_domain) != AMAZON_IN:
		raise NotSet(f"not set: Keepa Connector Settings default marketplace must be Amazon.in ({AMAZON_IN})")
	names = frappe.get_all("Sourcing Candidate", filters={"customer": retailer(), "status": "Matched"}, pluck="name")
	asins = []
	for name in names:
		candidate = frappe.get_doc("Sourcing Candidate", name)
		paired = paired_asins(candidate)
		asins += paired
		for row in candidate.variants:
			if row.passed and gap(candidate, row) and not paired:
				photo = match.first_photo(candidate, row)
				asins += [m.asin for m in candidate.matches if m.asin and m.group_photo == photo]
	asins = list(dict.fromkeys(asins))
	products = {}
	if asins:
		products = get_products(asins)
		count(run, "demand", "keepa_calls")
	run.keepa_asins = (run.keepa_asins or 0) + len(asins)
	each(run, "demand", lambda candidate: judge(candidate, products, gates))


def paired_asins(candidate):
	return [row.asin for row in candidate.variants if row.passed and row.asin and not gap(candidate, row)]


def lowest_bsr(asins, products):
	read_all = [(asin, read(products.get(asin) or {})) for asin in asins]
	ranked = sorted((item for item in read_all if item[1]["bsr"] is not None), key=lambda item: item[1]["bsr"])
	return ranked[0] if ranked else (read_all[0] if read_all else (None, read({})))


def best_similar(candidate, products, group_photo):
	return lowest_bsr([row.asin for row in candidate.matches if row.asin and row.group_photo == group_photo], products)


def judge(candidate, products, gates):
	failures = []
	similar = {}
	paired = paired_asins(candidate)
	family = lowest_bsr(paired, products) if paired else None
	for row in candidate.variants:
		if not row.passed:
			continue
		new = gap(candidate, row)
		if new and family:
			similar_asin, figures = family
		elif new:
			photo = match.first_photo(candidate, row)
			if photo not in similar:
				similar[photo] = best_similar(candidate, products, photo)
			similar_asin, figures = similar[photo]
		else:
			similar_asin, figures = None, read(products.get(row.asin) or {})
		row.update({key: value or 0 for key, value in figures.items()})
		add_missing(row, [key for key, value in figures.items() if value is None])
		row.lane = "new" if new else lane(figures, gates)
		if new:
			row.similar_asin = similar_asin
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
		if new and family:
			reason = f"family ASIN {similar_asin}: {reason}"
			if result != "pass":
				reason = f"no demand for this variant on its own: {reason}"
		elif new:
			reason = f"similar item {similar_asin}: {reason}"
		check(candidate, "demand", "Demand", result, reason, row.variant_id)
		if result != "pass":
			row.passed = 0
			failures.append((result, f"{row.variant_id}: {reason}"))

	if any(row.passed for row in candidate.variants):
		candidate.status = "Demand checked"
	else:
		stop(candidate, "demand", "; ".join(reason for _, reason in failures), retry=all(result == "not enough data" for result, _ in failures))
