import json
from contextlib import ExitStack
from unittest.mock import patch

import frappe
from frappe.utils.password import set_encrypted_password

SUPPLIER = "_Test NayaGlobal"
CUSTOMER = "_Test Sourcing Retailer"
STORE = "_test-se-store"
CATEGORY = "pet-supplies"
VERTEX_KEY = {"type": "service_account", "project_id": "vertex-test-project", "client_email": "test@vertex-test-project.iam.gserviceaccount.com"}

CATALOGUE_API = "Supplier Catalogue API Settings"
SETTINGS = {
	"store_connection": STORE,
	"server_drafting": 1,
	"request_timeout_s": 5,
	"products_per_category": 10,
	"shown_per_night": 10,
	"recheck_after_days": 0,
	"ranking_instructions": "Weigh what this store already sells well.",
	"rank_batch_size": 20,
	"rank_max_tokens": 16000,
	"web_search_for_ranking": 1,
	"run_hour": 1,
	"run_timeout_s": 14400,
	"nightly_run": 1,
	"match_results": 5,
	"match_model": "claude-test",
	"match_max_tokens": 1000,
	"match_max_images": 31,
	"demand_model": "claude-demand-test",
	"demand_max_tokens": 1000,
	"lens_country": "in",
	"listing_model": "claude-listing-test",
	"listing_max_tokens": 4000,
	"listing_max_images": 6,
	"image_model": "gemini-test-image",
	"listing_country_of_origin": "CN",
}
GATES = {
	"min_stock": 20,
	"require_stock": 1,
	"require_size": 1,
	"require_monthly_sold": 1,
	"max_moq": 5,
	"min_supplier_rating": 4,
	"min_ng_price": 1,
	"max_ng_price": 5000,
	"max_chargeable_kg": 1,
	"volumetric_divisor": 5000,
	"min_monthly_sold": 100,
	"max_bsr": 50000,
	"proven_monthly_sold": 200,
	"underserved_max_offers": 5,
	"demand_search_results": 10,
	"demand_min_same_kind": 1,
	"demand_stats_days": 90,
	"demand_term_min_words": 2,
	"demand_term_max_words": 5,
	"amazon_shipping": "Easy Ship",
	"price_cap": 1000,
	"stock_buffer": 5,
	"max_listed_qty": 30,
	"listed_qty": 10,
	"fulfillment_channel": "DEFAULT",
	"reshow_days": 30,
}


def set_single(doctype, values):
	for field, value in values.items():
		frappe.db.set_single_value(doctype, field, value)
	frappe.clear_document_cache(doctype, doctype)


def set_brands(*brands):
	frappe.db.delete("Listing Brand", {"parent": "Sales Engine Settings"})
	for n, (brand, covers) in enumerate(brands, 1):
		frappe.get_doc({"doctype": "Listing Brand", "parent": "Sales Engine Settings", "parenttype": "Sales Engine Settings", "parentfield": "listing_brands", "brand": brand, "covers": covers, "idx": n}).db_insert()
	frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")


def set_up_store():
	if not frappe.db.exists("Supplier", SUPPLIER):
		frappe.get_doc({"doctype": "Supplier", "supplier_name": SUPPLIER}).insert(ignore_permissions=True)
	if not frappe.db.exists("Customer", CUSTOMER):
		frappe.get_doc({"doctype": "Customer", "customer_name": CUSTOMER, "customer_type": "Company"}).insert(ignore_permissions=True)
	frappe.db.delete("Retailer Category", {"parent": CUSTOMER})
	frappe.get_doc({"doctype": "Retailer Category", "parent": CUSTOMER, "parenttype": "Customer", "parentfield": "retailer_categories", "category": CATEGORY, "idx": 1}).db_insert()
	if not frappe.db.exists("Retailer Channel", {"customer": CUSTOMER}):
		frappe.get_doc({"doctype": "Retailer Channel", "customer": CUSTOMER, "marketplace": "Amazon", "connection": STORE}).insert(ignore_permissions=True)
	set_single("Sales Engine Settings", SETTINGS)
	set_brands(("Naya", "Pet toys"), ("BlueSailor", "Home improvement"))
	catalogue = frappe.get_doc(CATALOGUE_API)
	catalogue.update({"supplier": SUPPLIER, "base_url": "https://ng.example.test", "destination_country": "IN", "api_key": "ng_live_test", "shipping_mode": "CIF (Air)"})
	catalogue.save(ignore_permissions=True)
	set_encrypted_password("Sales Engine Settings", "Sales Engine Settings", "sk-ant-test", "anthropic_api_key")
	set_encrypted_password("Sales Engine Settings", "Sales Engine Settings", "serp-test", "serpapi_api_key")
	set_encrypted_password("Sales Engine Settings", "Sales Engine Settings", json.dumps(VERTEX_KEY), "vertex_service_account_key")
	set_single("Sourcing Gates", GATES)


def agent_scores_everything(prompt, web_search, record):
	names = frappe.get_all("Sourcing Candidate", filters={"status": ["in", ["Priced", "Shown"]]}, pluck="name")
	ranked = [{"candidate": name, "score": 50, "reason": "Sells", "signals": []} for name in names if f'"{name}"' in prompt]
	return json.dumps({"ranked": ranked})


def no_commit():
	return patch("frappe.db.commit")


class Reply:
	def __init__(self, status, payload, headers=None):
		self.status_code = status
		self.ok = status < 400
		self.reason = "OK" if status < 400 else "Error"
		self.headers = headers or {}
		self._payload = payload

	def json(self):
		return self._payload


def ok(data):
	return Reply(200, {"success": True, "data": data, "request_id": "t"})


class FakeBuyerApi:
	def __init__(self, products=(), categories=(CATEGORY,), stores=()):
		self.products = {p["id"]: p for p in products}
		self.categories = list(categories)
		self.stores = list(stores)
		self.calls = []
		self.queued = []

	def __call__(self, method, url, headers=None, json=None, timeout=None):
		path = url.split("ng.example.test", 1)[1]
		self.calls.append((path, json))
		if self.queued:
			return self.queued.pop(0)
		if path == "/v1/categories":
			return ok({"categories": [{"id": c, "name": c} for c in self.categories]})
		if path == "/v1/stores":
			return ok({"stores": [{"id": s, "name": s} for s in self.stores]})
		if path == "/v1/products/list":
			summaries = [{"id": p["id"], "title": p["title"]} for p in self.products.values()]
			return ok({"products": summaries, "page": {"page": json["page"], "page_size": json["page_size"], "has_more": False}})
		if path == "/v1/products/detail":
			return ok({"product": self.products[json["product_id"]]})
		if path == "/v1/cost-estimate":
			return ok({"estimate": self.products[json["product_id"]]["estimate"]})
		raise AssertionError(path)


def variant(variant_id, colour, stock=50, weight=0.3, size=(20, 10, 5), price=180):
	return {
		"id": variant_id,
		"options": {"Color": colour},
		"image": f"https://img.example.test/{variant_id}.jpg",
		"price": {"amount": price, "currency": "INR"},
		"weight_kg": weight,
		"dimensions": {"length": size[0], "width": size[1], "height": size[2]} if size else None,
		"stock": stock,
	}


def product(product_id, variants, title="Auto-rotating cat ball", brand=None, moq=1, rating=4.6, bullets=("Rolls by itself",), description="A ball that rolls."):
	return {
		"id": product_id,
		"title": title,
		"description": description,
		"bullet_points": list(bullets),
		"images": [f"https://img.example.test/{product_id}.jpg"],
		"category": {"top": "Pet Supplies", "second": "Toys"},
		"brand": brand,
		"moq": moq,
		"monthly_sales": 2400,
		"dropship": True,
		"supplier": {"rating": rating},
		"attributes": {"Material": "Silicone"},
		"variants": variants,
		"estimate": {"unit": {"total": 230.0}, "duty": None},
	}


class Session:
	def __init__(self, api):
		self.request = api


def patched_api(api):
	stack = ExitStack()
	stack.enter_context(patch("alaiy_os_commerce.catalogue_api.requests.Session", lambda: Session(api)))
	stack.enter_context(patch("alaiy_os_commerce.catalogue_api.time.sleep"))
	return stack


def new_run(exact_match=1):
	return frappe.get_doc({"doctype": "Sourcing Run", "status": "Running", "started": frappe.utils.now_datetime(), "summary": json.dumps({}), "exact_match": exact_match}).insert(ignore_permissions=True)


def pulled(item):
	from sales_engine.sourcing import pull

	with patched_api(FakeBuyerApi([item])):
		pull.run(new_run())
	return frappe.get_doc("Sourcing Candidate", {"customer": CUSTOMER, "offer_id": item["id"]})


def gated(item):
	from sales_engine.sourcing import gates

	name = pulled(item).name
	gates.run(new_run())
	return frappe.get_doc("Sourcing Candidate", name)


def mariadb_commit():
	def commit():
		for name in ("sourcing_step", "sourcing_candidate"):
			try:
				frappe.db.sql(f"RELEASE SAVEPOINT {name}")
			except Exception:
				pass

	return patch("frappe.db.commit", side_effect=commit)


PROPOSAL = "Sales Engine Proposal"
APPLY_USER = "_test_proposal_apply@example.com"
BALL = product("2001", [variant("21", "Red", stock=50), variant("22", "Green", stock=12)])
DETAIL = {"id": 2001, "variants": [{"id": 21, "stock": 50}, {"id": 22, "stock": 12}]}


def shown():
	from sales_engine.sourcing import price

	candidate = gated(BALL)
	candidate.status = "Shown"
	for row, asin in zip(candidate.variants, ("B0RED", "B0GRN")):
		row.update({"passed": 1, "asin": asin, "product_type": "PET_TOY", "buy_box": 693, "nlc": 270.3, "sva": 519.2, "asp": 649})
		price.make_item(candidate, row)
	candidate.save(ignore_permissions=True)
	return candidate
