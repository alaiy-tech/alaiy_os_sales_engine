import math

import frappe
from alaiy_os_commerce import catalogue_api
from frappe.utils import flt

from sales_engine.sourcing import amazon
from sales_engine.sourcing.common import check, each, gap, missing, required, stop
from sales_engine.sourcing.gates import chargeable_kg
from sales_engine.sourcing.product import variant_values

NO_FEES = "not enough data: Amazon fees"
FEE_BAND_TOP = 1000
BELOW_FEE_BAND = 999


class FeesMissing(Exception):
	pass


def down9(x):
	return math.floor((x + 1) / 10) * 10 - 1


def up9(x):
	return math.ceil((x + 1) / 10) * 10 - 1


def landed_cost(estimate, gates):
	lines = {"product, freight and insurance": estimate["unit"]["total"]}
	if gates.workstream == "Buy FOB":
		duty = (estimate.get("duty") or {}).get("per_unit")
		if duty is None:
			return None, lines, "duty"
		lines["duty"] = duty
	if gates.workstream != "End to end":
		lines["Globali charges"] = gates.globali_per_unit
		lines["last mile"] = gates.last_mile_per_unit
	return round(sum(lines.values()), 2), lines, None


def amazon_fee(asin, price, kg, gates):
	if kg is None:
		return None
	band = next((row for row in sorted(gates.weight_bands, key=lambda row: row.max_kg) if row.max_kg >= kg), None)
	if band is None:
		return None
	total = amazon.fee(asin, price)
	if total is None:
		return None
	return total / (1 + gates.fee_gst_pct / 100) + band.fee


def margins(price, fee, landed, gst_pct, gates):
	net_sales = price / (1 + gst_pct / 100)
	gross = net_sales - fee - landed
	net = gross - gates.returns_pct / 100 * net_sales - gates.ads_pct / 100 * net_sales - gates.overhead_per_unit
	return {
		"net_sales": round(net_sales, 2),
		"gross": round(gross, 2),
		"gross_pct": round(gross / net_sales * 100, 2),
		"net": round(net, 2),
		"net_pct": round(net / net_sales * 100, 2),
	}


def passes(m, gates):
	return m["gross_pct"] >= gates.gross_gate_pct and m["net_pct"] >= gates.net_gate_pct


def floor_price(fee, landed, gst_pct, gates):
	g = gst_pct / 100
	gross_floor = (1 + g) * (fee + landed) / (1 - gates.gross_gate_pct / 100)
	net_floor = (1 + g) * (fee + landed + gates.overhead_per_unit) / (1 - (gates.net_gate_pct + gates.returns_pct + gates.ads_pct) / 100)
	return max(gross_floor, net_floor)


def launch_price(competitor, fee_at, landed, gst_pct, gates):
	def fee(at):
		value = fee_at(at)
		if value is None:
			raise FeesMissing
		return value

	def at(price):
		return margins(price, fee(price), landed, gst_pct, gates)

	try:
		floor = floor_price(fee(competitor or gates.price_cap), landed, gst_pct, gates)
		for _ in range(5):
			settled = floor_price(fee(up9(floor)), landed, gst_pct, gates)
			if up9(settled) == up9(floor):
				floor = settled
				break
			floor = settled
		else:
			return None, "price did not settle"

		if competitor:
			price = down9(competitor * (1 - gates.undercut_pct / 100))
			reason = f"₹{price} undercuts ₹{competitor:g} by {gates.undercut_pct:g}%"
			if price < floor:
				price = up9(floor)
				reason = f"₹{price} is the lowest price that passes both gates"
			if price > competitor:
				return None, "more expensive than Amazon"
		else:
			price = up9(floor)
			reason = f"₹{price} is the lowest price that passes both gates; no competitor price"

		from_ceiling = False
		if price > FEE_BAND_TOP:
			top = competitor or gates.price_cap
			ceiling = dead_zone_ceiling(at, top)
			if ceiling is None or price < ceiling:
				if passes(at(BELOW_FEE_BAND), gates):
					price, reason = BELOW_FEE_BAND, f"₹{BELOW_FEE_BAND}: above ₹{FEE_BAND_TOP} the referral fee takes more than the price adds"
				elif ceiling is not None and passes(at(ceiling), gates):
					price, reason, from_ceiling = ceiling, f"₹{ceiling}: the lowest price above ₹{FEE_BAND_TOP} that earns more than ₹{BELOW_FEE_BAND}", True
				else:
					return None, "price"

		if price > gates.price_cap and not from_ceiling:
			return None, "above the price cap"
		if not passes(at(price), gates):
			return None, f"the margin gates fail at ₹{price}"
		return price, reason
	except FeesMissing:
		return None, NO_FEES


def dead_zone_ceiling(at, top):
	target = at(BELOW_FEE_BAND)["net"]
	low, high = 0, (top - (FEE_BAND_TOP + 9)) // 10
	if high < 0 or at(FEE_BAND_TOP + 9 + 10 * high)["net"] < target:
		return None
	while low < high:
		middle = (low + high) // 2
		if at(FEE_BAND_TOP + 9 + 10 * middle)["net"] >= target:
			high = middle
		else:
			low = middle + 1
	return FEE_BAND_TOP + 9 + 10 * low


def price_gates():
	gates = frappe.get_single("Sourcing Gates")
	required(gates, "workstream", "shipping_mode", "fee_gst_pct", "gross_gate_pct", "net_gate_pct", "returns_pct", "ads_pct", "overhead_per_unit", "undercut_pct", "price_cap", "volumetric_divisor")
	if gates.workstream != "End to end":
		required(gates, "globali_per_unit", "last_mile_per_unit")
	return gates, {row.category: row.rate for row in gates.gst_rates}


def run(run):
	gates, rates = price_gates()
	each(run, "price", lambda candidate: price_candidate(candidate, gates, rates.get(candidate.category)))


@frappe.whitelist(methods=["POST"])
def set_landed_cost(candidate, variant_id, amount=None):
	frappe.only_for(["Admin", "System Manager"])
	candidate = frappe.get_doc("Sourcing Candidate", candidate)
	if not (candidate.status in ("Priced", "Shown") or (candidate.status == "Stopped" and candidate.stopped_step == "price")):
		frappe.throw(f"Only a product at pricing can take a landed cost; this one is {candidate.status}.")
	row = next((row for row in candidate.variants if row.variant_id == variant_id), None)
	if not row:
		frappe.throw(f"{candidate.name} has no variant {variant_id}.")
	if amount not in (None, "") and flt(amount) <= 0:
		frappe.throw("The landed cost must be more than zero. Leave it empty to go back to NayaGlobal's estimate.")
	row.manual_landed_cost = flt(amount) if amount not in (None, "") else 0

	failed_at_price = {c.variant_id for c in candidate.checks if c.step == "price" and c.result != "pass"}
	for variant in candidate.variants:
		if variant.variant_id in failed_at_price:
			variant.passed = 1
	candidate.checks = [c for c in candidate.checks if c.step != "price"]
	was_shown = candidate.status == "Shown"
	if candidate.status == "Stopped":
		candidate.update({"status": "Demand checked", "stop_reason": None, "stopped_step": None, "retry": 0})

	gates, rates = price_gates()
	price_candidate(candidate, gates, rates.get(candidate.category))
	if was_shown and candidate.status == "Priced":
		candidate.status = "Shown"
	candidate.save(ignore_permissions=True)
	return {"status": candidate.status}


def price_candidate(candidate, gates, gst_pct):
	failures = []
	for row in candidate.variants:
		if not row.passed:
			continue
		result, reason = price_variant(candidate, row, gates, gst_pct)
		if result != "pass":
			row.passed = 0
			failures.append((result, f"{row.variant_id}: {reason}"))
	if any(row.passed for row in candidate.variants):
		candidate.status = "Priced"
	else:
		stop(candidate, "price", "; ".join(reason for _, reason in failures), retry=all(result == "not enough data" for result, _ in failures))


def price_variant(candidate, row, gates, gst_pct):
	def fail(result, reason, name="Price"):
		check(candidate, "price", name, result, reason, row.variant_id)
		return result, reason

	if row.manual_landed_cost:
		landed, lines = row.manual_landed_cost, {"manual entry": row.manual_landed_cost}
	else:
		try:
			estimate = catalogue_api.cost_estimate(catalogue_api.Client.from_settings(), candidate.offer_id, row.variant_id, 1, catalogue_api.destination(), gates.shipping_mode)
		except catalogue_api.CatalogueAPIError as error:
			return fail("not enough data", f"not enough data: cost estimate ({error})", "Margin")
		landed, lines, missing_line = landed_cost(estimate, gates)
		if missing_line:
			return fail("not enough data", f"not enough data: {missing_line}", "Margin")
	if gst_pct is None:
		return fail("not enough data", "not enough data: GST", "Margin")

	kg = chargeable_kg(variant_values(candidate, row.variant_id), gates)
	absent = missing(row)
	competitor = row.buy_box if "buy_box" not in absent else (row.lowest_new if "lowest_new" not in absent else None)
	new = gap(candidate, row)
	if new:
		competitor = None
	elif competitor is None and ("offers" in absent or row.offers):
		return fail("not enough data", "not enough data: competitor price")
	fee_asin = row.similar_asin if new else row.asin

	def fee_at(at):
		return amazon_fee(fee_asin, at, kg, gates)

	launch, reason = launch_price(competitor, fee_at, landed, gst_pct, gates)
	if launch is None:
		return fail("not enough data" if reason.startswith("not enough data") else "fail", reason)

	fee = fee_at(launch)
	m = margins(launch, fee, landed, gst_pct, gates)
	row.update({
		"cost_lines": frappe.as_json(lines),
		"landed_cost": landed,
		"gst_rate": gst_pct,
		"amazon_fees": round(fee, 2),
		"launch_price": launch,
		"gross_margin": m["gross"],
		"gross_margin_pct": m["gross_pct"],
		"net_margin": m["net"],
		"net_margin_pct": m["net_pct"],
	})
	check(candidate, "price", "Price", "pass", reason, row.variant_id)
	check(candidate, "price", "Margin", "pass", f"gross margin {m['gross_pct']}%; the net margin gate passes", row.variant_id)
	return "pass", reason
