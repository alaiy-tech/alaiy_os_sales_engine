import re

import frappe

from sales_engine.sourcing.common import check, count, missing, required, retailer, stop


def chargeable_kg(supplier_product, gates):
	sizes = (supplier_product.weight, supplier_product.length, supplier_product.width, supplier_product.height)
	if not all(sizes):
		return None
	weight, length, width, height = sizes
	return max(weight, length * width * height / gates.volumetric_divisor)


def variant_results(row, supplier_product, gates):
	no_stock = "stock" in missing(row)
	absent = [
		name
		for name, value in (
			("weight", supplier_product.weight),
			("length", supplier_product.length),
			("width", supplier_product.width),
			("height", supplier_product.height),
			("cost", supplier_product.cost_price),
		)
		if not value
	]
	if no_stock:
		absent.append("stock")
	results = [("Data", "not enough data", "not enough data: " + ", ".join(absent)) if absent else ("Data", "pass", "")]

	if no_stock:
		results.append(("Stock", "not enough data", "not enough data: stock"))
	elif row.stock < gates.min_stock:
		results.append(("Stock", "fail", f"stock {row.stock} is below {gates.min_stock}"))
	else:
		results.append(("Stock", "pass", f"stock {row.stock}"))

	kg = chargeable_kg(supplier_product, gates)
	if kg is None:
		results.append(("Size", "not enough data", "not enough data: weight or size"))
	elif kg > gates.max_chargeable_kg:
		results.append(("Size", "fail", f"chargeable weight {round(kg, 2)} kg is above {gates.max_chargeable_kg} kg"))
	else:
		results.append(("Size", "pass", f"chargeable weight {round(kg, 2)} kg"))
	return results


def product_results(candidate, supplier_products, gates):
	first = supplier_products[0]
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

	allowed = {row.brand.strip().lower() for row in gates.allowed_brands}
	if first.brand and first.brand.strip().lower() not in allowed:
		results.append(("Brand", "fail", f"brand {first.brand} is not an allowed brand"))
	else:
		results.append(("Brand", "pass", first.brand or "no brand"))

	texts = [("title", first.title), ("bullet points", first.bullet_points), ("description", first.description)]
	for supplier_product in supplier_products:
		for value in (frappe.parse_json(supplier_product.specs or "{}") or {}).values():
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
	names = frappe.get_all(
		"Sourcing Candidate",
		filters={"customer": retailer(), "status": "Pulled"},
		order_by="creation asc",
		pluck="name",
	)
	for name in names:
		candidate = frappe.get_doc("Sourcing Candidate", name)
		supplier_products = {row.supplier_product: frappe.get_doc("Supplier Product", row.supplier_product) for row in candidate.variants}

		failures = []
		for check_name, result, reason in product_results(candidate, list(supplier_products.values()), gates):
			check(candidate, "gates", check_name, result, reason)
			if result != "pass":
				failures.append((result, reason))

		variant_failures = []
		for row in candidate.variants:
			results = variant_results(row, supplier_products[row.supplier_product], gates)
			for check_name, result, reason in results:
				check(candidate, "gates", check_name, result, reason, row.variant_id)
			row.passed = 1 if all(result == "pass" for _, result, _ in results) else 0
			variant_failures += [(result, f"{row.variant_id}: {reason}") for _, result, reason in results if result != "pass"]

		if not any(row.passed for row in candidate.variants):
			failures += variant_failures
		if failures:
			reasons = list(dict.fromkeys(reason for _, reason in failures))
			stop(candidate, "gates", "; ".join(reasons), retry=all(result == "not enough data" for result, _ in failures))
			count(run, "gates", "stopped")
		else:
			candidate.status = "Shortlisted"
			count(run, "gates", "shortlisted")
		candidate.last_run = run.name
		candidate.save(ignore_permissions=True)
		frappe.db.commit()
