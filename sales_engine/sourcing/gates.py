import re

import frappe

from sales_engine.sourcing import product
from sales_engine.sourcing.common import check, count, each, missing, required, stop

OK = ("pass", "not checked")


def has_size(values):
	return all((values.length, values.width, values.height))


def chargeable_kg(values, gates):
	if has_size(values):
		return max(values.weight or 0, values.length * values.width * values.height / gates.volumetric_divisor)
	if values.weight and not gates.require_size:
		return values.weight
	return None


def variant_results(row, values, gates):
	no_stock = "stock" in missing(row)
	skip_stock = no_stock and not gates.require_stock
	sizes = [("length", values.length), ("width", values.width), ("height", values.height)] if gates.require_size else []
	absent = [
		name
		for name, value in [("weight", values.weight or has_size(values)), *sizes, ("cost", values.cost_price)]
		if not value
	]
	if no_stock and not skip_stock:
		absent.append("stock")
	results = [("Data", "not enough data", "not enough data: " + ", ".join(absent)) if absent else ("Data", "pass", "")]

	if skip_stock:
		results.append(("Stock", "not checked", "not checked: NayaGlobal gives no stock"))
	elif no_stock:
		results.append(("Stock", "not enough data", "not enough data: stock"))
	elif row.stock < gates.min_stock:
		results.append(("Stock", "fail", f"stock {row.stock} is below {gates.min_stock}"))
	else:
		results.append(("Stock", "pass", f"stock {row.stock}"))

	kg = chargeable_kg(values, gates)
	if kg is None:
		results.append(("Size", "not enough data", "not enough data: weight or size"))
	elif kg > gates.max_chargeable_kg:
		results.append(("Size", "fail", f"chargeable weight {round(kg, 2)} kg is above {gates.max_chargeable_kg} kg"))
	elif not has_size(values):
		results.append(("Size", "pass", f"{round(kg, 2)} kg; size not given: checked on weight only"))
	else:
		results.append(("Size", "pass", f"chargeable weight {round(kg, 2)} kg"))
	return results


def product_results(candidate, values_list, gates):
	first = values_list[0]
	results = []

	if not first.moq:
		results.append(("MOQ", "not enough data", "not enough data: MOQ"))
	elif first.moq > gates.max_moq:
		results.append(("MOQ", "fail", f"MOQ {first.moq:g} is above {gates.max_moq}"))
	else:
		results.append(("MOQ", "pass", f"MOQ {first.moq:g}"))

	if not first.supplier_rating:
		results.append(("Supplier", "not enough data", "not enough data: supplier rating"))
	elif first.supplier_rating < gates.min_supplier_rating:
		results.append(("Supplier", "fail", f"supplier rating {first.supplier_rating} is below {gates.min_supplier_rating}"))
	else:
		results.append(("Supplier", "pass", f"supplier rating {first.supplier_rating}"))

	blocked_brands = {row.brand.strip().lower() for row in gates.blocked_brands}
	if first.brand and first.brand.strip().lower() in blocked_brands:
		results.append(("Brand", "fail", f"brand {first.brand} is a blocked brand"))
	else:
		results.append(("Brand", "pass", first.brand or "no brand"))

	texts = [("title", first.title), ("bullet points", first.bullet_points), ("description", first.description)]
	for values in values_list:
		for value in (values.specs or {}).values():
			texts.append(("specs", " ".join(value) if isinstance(value, list) else str(value)))
	blocked = None
	for row in gates.blocked_terms:
		pattern = re.compile(r"\b" + re.escape(row.term.strip()) + r"\b", re.IGNORECASE)
		place = next((field for field, text in texts if text and pattern.search(text)), None)
		if place:
			blocked = f"blocked term '{row.term}' in {place}"
			break
	results.append(("Blocked terms", "fail", blocked) if blocked else ("Blocked terms", "pass", ""))

	restricted = {row.category.strip() for row in gates.restricted_categories}
	if candidate.category in restricted:
		results.append(("Restricted", "fail", f"category {candidate.category} is restricted"))
	else:
		results.append(("Restricted", "pass", ""))
	return results


def run(run):
	gates = frappe.get_single("Sourcing Gates")
	required(gates, "min_stock", "max_chargeable_kg", "volumetric_divisor", "max_moq", "min_supplier_rating")
	each(run, "gates", lambda candidate: gate_counted(run, candidate, gates))


def gate_counted(run, candidate, gates):
	gate(candidate, gates)
	if candidate.status == "Shortlisted":
		count(run, "gates", "variants passed", sum(1 for row in candidate.variants if row.passed))


def gate(candidate, gates):
	offered = {str(values.supplier_product_id): values for values in product.all_values(candidate)}
	failures = []
	for check_name, result, reason in product_results(candidate, list(offered.values()), gates):
		check(candidate, "gates", check_name, result, reason)
		if result != "pass":
			failures.append((result, reason))

	variant_failures = []
	for row in candidate.variants:
		if row.variant_id in offered:
			results = variant_results(row, offered[row.variant_id], gates)
		else:
			results = [("Offered", "fail", f"variant {row.variant_id} is no longer offered by NayaGlobal")]
		for check_name, result, reason in results:
			check(candidate, "gates", check_name, result, reason, row.variant_id)
		row.passed = 1 if all(result in OK for _, result, _ in results) else 0
		variant_failures += [(result, f"{row.variant_id}: {reason}") for _, result, reason in results if result not in OK]

	if not any(row.passed for row in candidate.variants):
		failures += variant_failures
	if failures:
		reasons = list(dict.fromkeys(reason for _, reason in failures))
		stop(candidate, "gates", "; ".join(reasons), retry=all(result == "not enough data" for result, _ in failures))
	else:
		candidate.status = "Shortlisted"
