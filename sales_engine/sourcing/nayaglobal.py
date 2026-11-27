import time

import frappe
import requests

from sales_engine.sourcing.common import NotSet, required

MAX_WAITS = 5


def call(path, body=None, method="POST", headers=None):
	settings = frappe.get_single("Sales Engine Settings")
	required(settings, "buyer_api_url", "destination_country", "request_timeout_s")
	key = (settings.get_password("buyer_api_key", raise_exception=False) or "").strip()
	if not key:
		raise NotSet("not set: buyer_api_key")
	url = settings.buyer_api_url.rstrip("/") + path
	headers = {"Authorization": "Bearer " + key, **(headers or {})}
	waits = 0
	while True:
		try:
			response = requests.request(method, url, headers=headers, json=body, timeout=settings.request_timeout_s)
		except requests.RequestException as e:
			frappe.throw(f"NayaGlobal {path}: {type(e).__name__}")
		if response.status_code == 429:
			if waits == MAX_WAITS:
				frappe.throw(f"NayaGlobal {path}: rate limited")
			waits += 1
			time.sleep(int(response.headers.get("Retry-After") or 1))
			continue
		if response.status_code == 502:
			frappe.throw(f"NayaGlobal {path}: outcome unknown (HTTP 502)")
		try:
			payload = response.json()
		except ValueError:
			frappe.throw(f"NayaGlobal {path}: HTTP {response.status_code} with no JSON reply")
		if not payload.get("success"):
			error = payload.get("error") or {}
			frappe.throw(f"NayaGlobal {path}: {error.get('code')} {error.get('message')}")
		return payload["data"]


def destination():
	return {"country": frappe.get_single("Sales Engine Settings").destination_country}


def categories():
	return [category["id"] for category in call("/v1/categories", method="GET")["categories"]]


def stores():
	return [store["id"] for store in call("/v1/stores", method="GET")["stores"]]


def list_products(category_id, page, by="category_id"):
	gates = frappe.get_single("Sourcing Gates")
	required(gates, "max_moq", "min_supplier_rating", "min_ng_price", "max_ng_price")
	data = call("/v1/products/list", {
		"destination": destination(),
		by: category_id,
		"max_moq": gates.max_moq,
		"min_supplier_rating": gates.min_supplier_rating,
		"price": {"min": gates.min_ng_price, "max": gates.max_ng_price},
		"sort": {"field": "monthly_sales", "order": "desc"},
		"page": page,
		"page_size": 50,
	})
	return data["products"], data["page"]["has_more"]


def product_detail(product_id):
	return call("/v1/products/detail", {"destination": destination(), "product_id": product_id})["product"]


def order_body(product_id, variant_id, quantity, shipping_mode):
	return {
		"destination": destination(),
		"product_id": product_id,
		"variant_id": variant_id,
		"quantity": quantity,
		"shipping_mode": shipping_mode,
	}


def cost_estimate(product_id, variant_id, shipping_mode):
	return call("/v1/cost-estimate", order_body(product_id, variant_id, 1, shipping_mode))["estimate"]


def place_order(body, key):
	return call("/v1/orders", body, headers={"Idempotency-Key": key})["order"]
