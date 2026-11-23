import re
import time

import frappe
from alaiy_os_connector_amazon_sp_api.spapi import listings
from alaiy_os_connector_amazon_sp_api.spapi.auth import LwaError
from alaiy_os_connector_amazon_sp_api.spapi.client import SpApiClient, SpApiError
from frappe.utils import today

OFFERS_PATH = "/batches/products/pricing/v0/itemOffers"
# Amazon's limits: 20 items per offers batch at 0.1 requests a second, 20 catalog keywords.
OFFERS_BATCH = 20
OFFERS_WAIT_SECONDS = 10
MAX_KEYWORDS = 20
AMAZON_ERRORS = (SpApiError, LwaError, frappe.ValidationError)


def run():
	summary = {"candidates": 0, "matched": 0, "no_match": 0, "no_keywords": 0, "asins": 0, "keepa_tokens": 0, "errors": []}
	settings = frappe.get_doc("Sales Engine Settings")
	missing = [f for f in ("amazon_connection", "matches_per_candidate") if not settings.get(f)]
	if missing:
		summary["stopped"] = f"not set: {', '.join(missing)}"
	else:
		match_candidates(settings, summary)

	frappe.get_doc({
		"doctype": "Sales Engine Run",
		"kind": "match",
		"operator": frappe.session.user,
		"summary": frappe.as_json(summary),
	}).insert(ignore_permissions=True)
	return summary


def match_candidates(settings, summary):
	candidates = frappe.get_all(
		"Sales Product",
		filters={"status": "Candidate", "source_path": "Supply-led", "matched_on": ["is", "not set"]},
		fields=["name", "ng_title"],
		order_by="creation asc",
	)
	summary["candidates"] = len(candidates)
	if not candidates:
		return

	connection = settings.amazon_connection
	marketplace = frappe.db.get_value("Amazon Connection", connection, "primary_marketplace")
	if not marketplace:
		summary["stopped"] = f"no Amazon connection {connection}"
		return
	marketplace_id = frappe.db.get_value("Amazon Marketplace", marketplace, "marketplace_id")

	per_candidate = min(settings.matches_per_candidate, OFFERS_BATCH)
	group_size = OFFERS_BATCH // per_candidate
	offers_read = False
	for start in range(0, len(candidates), group_size):
		try:
			found = search_group(candidates[start : start + group_size], connection, per_candidate, summary)
			asins = list(dict.fromkeys(hit["asin"] for hits in found.values() for hit in hits))
			offers = {}
			if asins:
				if offers_read:
					time.sleep(OFFERS_WAIT_SECONDS)
				offers = read_offers(asins, connection, marketplace_id)
				offers_read = True
		except AMAZON_ERRORS as error:
			summary["stopped"] = f"Amazon: {error}"
			return

		summary["asins"] += len(asins)
		for name, hits in found.items():
			save_matches(name, hits, offers, summary)


def search_group(group, connection, per_candidate, summary):
	found = {}
	for candidate in group:
		keywords = list(dict.fromkeys(re.findall(r"[a-z0-9]+", (candidate.ng_title or "").lower())))[:MAX_KEYWORDS]
		# One word is too vague to match, and the connector reads a 10-letter word as an ASIN.
		if len(keywords) < 2:
			frappe.db.set_value("Sales Product", candidate.name, "matched_on", today())
			summary["no_keywords"] += 1
			continue
		try:
			hits = listings.search_catalog(",".join(keywords), page_size=per_candidate, connection=connection)
		except SpApiError as error:
			if error.status_code != 400:
				raise
			summary["errors"].append(f"{candidate.name}: {error}")
			continue
		found[candidate.name] = [hit for hit in hits if hit.get("asin")][:per_candidate]
	return found


def read_offers(asins, connection, marketplace_id):
	requests = [
		{
			"uri": f"/products/pricing/v0/items/{asin}/offers",
			"method": "GET",
			"MarketplaceId": marketplace_id,
			"ItemCondition": "New",
			"CustomerType": "Consumer",
		}
		for asin in asins
	]
	response = SpApiClient(connection).post(OFFERS_PATH, body={"requests": requests}, context="pricing")

	offers = {}
	for entry in response.get("responses") or []:
		if (entry.get("status") or {}).get("statusCode") != 200:
			continue
		offer_summary = ((entry.get("body") or {}).get("payload") or {}).get("Summary")
		if offer_summary is None:
			continue
		buy_box = next((rupees(row) for row in offer_summary.get("BuyBoxPrices") or [] if is_new(row)), None)
		lowest = [rupees(row) for row in offer_summary.get("LowestPrices") or [] if is_new(row)]
		offers[entry["request"]["Asin"]] = {
			"buy_box_price": buy_box,
			"price": min((price for price in lowest if price is not None), default=None),
			"offer_count": offer_summary.get("TotalOfferCount"),
			"offers_read": 1,
		}
	return offers


def is_new(row):
	return str(row.get("condition")).lower() == "new"


def rupees(row):
	price = row.get("LandedPrice") or row.get("ListingPrice") or {}
	return price.get("Amount") if price.get("CurrencyCode") == "INR" else None


def save_matches(name, hits, offers, summary):
	doc = frappe.get_doc("Sales Product", name)
	doc.set("matches", [
		{"asin": hit["asin"], "title": hit.get("title"), "image": hit.get("image_url"), **offers.get(hit["asin"], {})}
		for hit in hits
	])
	doc.matched_on = today()
	doc.save(ignore_permissions=True)
	summary["matched" if hits else "no_match"] += 1
