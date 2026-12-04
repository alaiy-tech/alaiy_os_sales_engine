import hashlib
import json

import frappe
from alaiy_os_commerce import catalogue_api
from alaiy_os_commerce.categories import get_categories
from frappe.utils import add_days, now_datetime

from sales_engine.sourcing.common import NotSet, advance, count, most, note_error, required, retailer, save_cache, track, working_on


def run(run):
	settings = frappe.get_single("Sales Engine Settings")
	gates = frappe.get_single("Sourcing Gates")
	if not run.products_asked:
		required(settings, "products_per_category")
	required(gates, "max_moq", "min_supplier_rating", "min_ng_price", "max_ng_price", "reshow_days")
	required(catalogue_api.settings(), "base_url", "api_key")
	customer = retailer()
	listing = catalogue_api.categories_and_stores()
	categories = {row["id"] for row in listing["categories"]}
	stores = {row["id"] for row in listing["stores"]}
	filters = gate_filters(gates)

	sources = []
	chosen = get_categories(customer)
	if not chosen:
		chosen = [row["id"] for row in listing["categories"]]
		count(run, "pull", "searched all NayaGlobal categories", len(chosen))
	for category in chosen:
		by = "store_id" if category in stores else "category_id"
		if category not in categories | stores:
			count(run, "pull", "unknown category")
			note_error(run, f"pull: {category} is neither a NayaGlobal category nor a NayaGlobal store")
			continue
		cursor = Cursor(customer, category, filters)
		sources.append((category, offers(by, category, filters, cursor, run)))

	track(run, "pull", total=run.products_asked or settings.products_per_category * len(sources), done=0)
	seen = set()
	if run.products_asked:
		pull_in_turn(run, customer, rotated(sources, run), gates.reshow_days, seen)
	else:
		for category, summaries in sources:
			added = 0
			while added < settings.products_per_category:
				summary = next(summaries, None)
				if summary is None:
					break
				if take(run, customer, category, summary, gates.reshow_days, seen):
					added += 1
	summary = frappe.parse_json(run.summary or "{}").get("pull", {})
	if summary.get("listing error") and not summary.get("added"):
		raise RuntimeError("no product pulled: every NayaGlobal listing the run read failed")


def rotated(sources, run):
	"""A manual run takes one product from each category in turn and may stop before the last category; each run
	starts the turn on the next category so the first few categories do not take every run's products."""
	if not sources:
		return sources
	start = frappe.db.count("Sourcing Run", {"name": ["!=", run.name]}) % len(sources)
	return sources[start:] + sources[:start]


def pull_in_turn(run, customer, sources, reshow_days, seen):
	added = 0
	while sources and added < run.products_asked:
		for source in list(sources):
			if added == run.products_asked:
				break
			category, summaries = source
			for summary in summaries:
				if take(run, customer, category, summary, reshow_days, seen):
					added += 1
					break
			else:
				sources.remove(source)


CURSOR = "pull cursor"


class Cursor:
	"""Where the last run stopped reading one category's catalogue. NayaGlobal lists a category best sellers
	first, so starting each run on page 1 would walk past the same products every night; a run starts on the
	page the one before it stopped on and goes round to page 1 after the last page."""

	def __init__(self, customer, category, filters):
		self.source = frappe.as_json({"customer": customer, "category": category, "filters": filters})
		self.name = hashlib.sha1(f"{CURSOR}\n{self.source}".encode()).hexdigest()

	def page(self):
		value = frappe.db.get_value("Sourcing Cache", self.name, "value")
		return max(1, frappe.utils.cint((json.loads(value) if value else {}).get("page")))

	def save(self, page):
		save_cache(self.name, CURSOR, self.source, {"page": page})


def offers(by, category, filters, cursor=None, run=None):
	"""Every offer in the category once, from the cursor's page to the last page, then from page 1 up to it."""
	first = cursor.page() if cursor else 1
	page, wrapped = first, first == 1
	while True:
		try:
			products, has_more = catalogue_api.list_products(by, category, filters, page)
		except NotSet:
			raise
		except Exception:
			if run is None:
				raise
			# A listing that times out or is rate limited ends this category for the run, not the whole pull.
			note_error(run, f"pull: {category} page {page}: {frappe.get_traceback()}")
			count(run, "pull", "listing error")
			return
		if cursor:
			cursor.save(page if has_more or products else 1)
		yield from products
		if has_more and products:
			page += 1
		elif wrapped:
			if cursor:
				cursor.save(1)
			return
		else:
			page, wrapped = 1, True
		if wrapped and page >= first > 1:
			return


def take(run, customer, category, summary, reshow_days, seen=None):
	offer_id = str(summary["id"])
	if seen is not None:
		if offer_id in seen:
			# The same offer listed again in this run (on a later page, or in another category): it was already
			# taken or tried, so never read or check it twice in one run.
			count(run, "pull", "seen earlier this run")
			return False
		seen.add(offer_id)
	if not wanted(customer, summary["id"], reshow_days):
		count(run, "pull", "already a candidate")
		return False
	frappe.db.savepoint("sourcing_candidate")
	try:
		product = catalogue_api.detail(summary["id"])
		working_on(run, summary["id"], summary.get("title"), len(product["variants"]))
		frappe.db.savepoint("sourcing_candidate")
		add(customer, category, product, run)
	except NotSet:
		raise
	except Exception:
		frappe.db.rollback(save_point="sourcing_candidate")
		note_error(run, f"pull: product {summary['id']}: {frappe.get_traceback()}")
		count(run, "pull", "error")
		return False
	count(run, "pull", "added")
	count(run, "pull", "variants", len(product["variants"]))
	most(run, "pull", "most variants", len(product["variants"]))
	advance(run, "pull")
	frappe.db.commit()
	return True


def gate_filters(gates):
	required(gates, "max_moq", "min_supplier_rating", "min_ng_price", "max_ng_price")
	return {
		"max_moq": gates.max_moq,
		"min_supplier_rating": gates.min_supplier_rating,
		"price": {"min": gates.min_ng_price, "max": gates.max_ng_price},
	}


def wanted(customer, offer_id, reshow_days):
	earlier = frappe.get_all(
		"Sourcing Candidate",
		filters={"customer": customer, "offer_id": offer_id},
		fields=["status", "retry", "modified"],
	)
	cutoff = add_days(now_datetime(), -reshow_days)
	return all(
		(row.status == "Rejected" or (row.status == "Stopped" and not row.retry)) and row.modified < cutoff
		for row in earlier
	)


def supplier_rows(product):
	rows = []
	for variant in product["variants"]:
		dimensions = variant.get("dimensions") or {}
		images = [url for url in [variant.get("image"), *product.get("images", [])] if url]
		rows.append({
			"supplier_product_id": variant["id"],
			"supplier_offer_id": product["id"],
			"title": product["title"],
			"brand": product.get("brand"),
			"category": (product.get("category") or {}).get("top"),
			"cost_price": (variant.get("price") or {}).get("amount"),
			"currency": ((variant.get("price") or {}).get("currency") or "").upper() or None,
			"moq": product.get("moq"),
			"weight": variant.get("weight_kg"),
			"length": dimensions.get("length"),
			"width": dimensions.get("width"),
			"height": dimensions.get("height"),
			"specs": {**(product.get("attributes") or {}), **(variant.get("options") or {})},
			"options": list(variant.get("options") or {}) or None,
			"images": images or None,
			"description": product.get("description"),
			"bullet_points": "\n".join(product.get("bullet_points") or []) or None,
			"monthly_sales": product.get("monthly_sales"),
			"supplier_rating": (product.get("supplier") or {}).get("rating"),
			"fulfilment": "Drop Ship" if product.get("dropship") else None,
		})
	return rows


def variant_stock(variant):
	return {
		"stock": variant.get("stock") or 0,
		"stock_read_at": now_datetime(),
		"missing": frappe.as_json(["stock"] if variant.get("stock") is None else []),
	}


def refresh(candidate):
	product = catalogue_api.detail(candidate.offer_id)
	candidate.product_data = frappe.as_json(product)
	candidate.variant_count = len(product["variants"])
	variants = {str(variant["id"]): variant for variant in product["variants"]}
	for row in candidate.variants:
		if row.variant_id in variants:
			row.update(variant_stock(variants[row.variant_id]))


def add(customer, category, product, run):
	frappe.get_doc({
		"doctype": "Sourcing Candidate",
		"customer": customer,
		"offer_id": product["id"],
		"category": category,
		"status": "Pulled",
		"last_run": run.name,
		"product_data": frappe.as_json(product),
		"variant_count": len(product["variants"]),
		"variants": [
			{
				"variant_id": variant["id"],
				"options": frappe.as_json(variant.get("options") or {}),
				**variant_stock(variant),
			}
			for variant in product["variants"]
		],
	}).insert(ignore_permissions=True)
