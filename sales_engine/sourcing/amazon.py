import frappe
from alaiy_os_connector_amazon_sp_api.spapi.client import SpApiClient, SpApiError
from alaiy_os_connector_amazon_sp_api.spapi.constants import (
	CATALOG_ITEMS_PATH,
	CATALOG_MAX_IDENTIFIERS,
	CATALOG_VARIATION_RELATIONSHIP,
)
from alaiy_os_connector_amazon_sp_api.spapi.listings import search_catalog
from alaiy_os_connector_amazon_sp_api.spapi.pricing import competitive_summary

__all__ = ["already_sold", "buy_box", "family", "fee", "offer_counts", "search_catalog"]

OFFERS_BATCH_PATH = "/batches/products/pricing/v0/itemOffers"


def store():
	return frappe.get_single("Sales Engine Settings").store_connection


def read_items(asins):
	connection = frappe.get_doc("Amazon Connection", store())
	marketplace_id = frappe.get_cached_doc("Amazon Marketplace", connection.primary_marketplace).marketplace_id
	client = SpApiClient(connection.name)
	items = []
	for start in range(0, len(asins), CATALOG_MAX_IDENTIFIERS):
		reply = client.get(CATALOG_ITEMS_PATH, params={
			"marketplaceIds": marketplace_id,
			"identifiers": ",".join(asins[start:start + CATALOG_MAX_IDENTIFIERS]),
			"identifiersType": "ASIN",
			"includedData": "summaries,images,productTypes,relationships",
		}, context="listing")
		items += reply.get("items") or []
	return items


def describe(item):
	summary = (item.get("summaries") or [{}])[0]
	images = (item.get("images") or [{}])[0].get("images") or []
	product_types = item.get("productTypes") or []
	return {
		"asin": item["asin"],
		"title": summary.get("itemName"),
		"brand": summary.get("brand"),
		"image_url": images[0].get("link") if images else None,
		"product_type": product_types[0].get("productType") if product_types else None,
		"attributes": {key: summary.get(key) for key in ("color", "size", "style") if summary.get(key)},
	}


def variation(item, key):
	for block in item.get("relationships") or []:
		for relation in block.get("relationships") or []:
			if (relation.get("type") or "").upper() == CATALOG_VARIATION_RELATIONSHIP:
				return relation.get(key) or []
	return []


def family(asin):
	items = read_items([asin])
	if not items:
		return None
	parents = variation(items[0], "parentAsins")
	parent = read_items([parents[0]]) if parents else []
	if not parent:
		return {"parent_asin": None, "children": [describe(items[0])]}
	children = variation(parent[0], "childAsins")
	return {"parent_asin": parents[0], "children": [describe(child) for child in read_items(children)]}


def buy_box(asins):
	summary = competitive_summary(asins, connection=store())
	return {asin: (summary.get(asin) or {}).get("buy_box_price") for asin in asins}


def offer_counts(asins):
	connection = frappe.get_doc("Amazon Connection", store())
	marketplace_id = frappe.get_cached_doc("Amazon Marketplace", connection.primary_marketplace).marketplace_id
	client = SpApiClient(connection.name)
	counts = {asin: None for asin in asins}
	for start in range(0, len(asins), 20):
		reply = client.post(OFFERS_BATCH_PATH, body={"requests": [
			{"uri": f"/products/pricing/v0/items/{asin}/offers", "method": "GET", "MarketplaceId": marketplace_id, "ItemCondition": "New"}
			for asin in asins[start:start + 20]
		]}, context="pricing")
		for entry in (reply or {}).get("responses") or []:
			if (entry.get("status") or {}).get("statusCode") != 200:
				continue
			payload = (entry.get("body") or {}).get("payload") or {}
			asin = (entry.get("request") or {}).get("Asin") or payload.get("ASIN")
			total = (payload.get("Summary") or {}).get("TotalOfferCount")
			if asin in counts and total is not None:
				counts[asin] = int(total)
	return counts


def already_sold(asin):
	return bool(frappe.db.exists("Amazon Product Listing", {"connection": store(), "asin": asin}))


def fee(asin, price):
	connection = frappe.get_doc("Amazon Connection", store())
	marketplace_id = frappe.get_cached_doc("Amazon Marketplace", connection.primary_marketplace).marketplace_id
	try:
		reply = SpApiClient(connection.name).post(f"/products/fees/v0/items/{asin}/feesEstimate", body={"FeesEstimateRequest": {
			"MarketplaceId": marketplace_id,
			"IsAmazonFulfilled": False,
			"PriceToEstimateFees": {"ListingPrice": {"Amount": price, "CurrencyCode": "INR"}},
			"Identifier": f"{asin}-{price}",
		}})
	except (SpApiError, frappe.ValidationError):
		return None
	result = (reply.get("payload") or reply).get("FeesEstimateResult") or {}
	if result.get("Status") != "Success":
		return None
	return float(result["FeesEstimate"]["TotalFeesEstimate"]["Amount"])
