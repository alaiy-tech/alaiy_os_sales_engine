import json
from unittest.mock import MagicMock, patch

import frappe
from alaiy_os_connector_amazon_sp_api.spapi.client import SpApiError
from frappe.tests import IntegrationTestCase
from frappe.utils import today

from sales_engine import match

CONNECTION = "_test-se-match-connection"
MARKETPLACE = "_TEST-SE-MATCH-IN"
MARKETPLACE_ID = "_TEST_SE_MATCH_ID"


def money(amount, currency="INR"):
	return {"CurrencyCode": currency, "Amount": amount}


def offer_entry(asin, buy_box=None, lowest=(), offers=3, status=200, buy_box_condition="New", currency="INR"):
	summary = {
		"TotalOfferCount": offers,
		"BuyBoxPrices": [] if buy_box is None else [{"condition": buy_box_condition, "LandedPrice": money(buy_box, currency), "ListingPrice": money(buy_box, currency), "Shipping": money(0, currency)}],
		"LowestPrices": [{"condition": "New", "fulfillmentChannel": "Merchant", "LandedPrice": money(price, currency), "ListingPrice": money(price, currency), "Shipping": money(0, currency)} for price in lowest],
	}
	return {"status": {"statusCode": status}, "request": {"Asin": asin}, "body": {"payload": {"ASIN": asin, "Summary": summary}} if status == 200 else {"errors": [{"code": "InvalidInput"}]}}


def hit(asin, title="Silicone spatula set"):
	return {"asin": asin, "title": title, "brand": "Other", "image_url": f"https://example.com/{asin}.jpg", "product_type": "KITCHEN"}


def amazon(hits, entries=None):
	search = patch("sales_engine.match.listings.search_catalog", side_effect=hits if callable(hits) else lambda *a, **k: hits)
	client = MagicMock()

	def post(path, body=None, context=None):
		asked = [row["uri"].split("/")[5] for row in body["requests"]]
		known = {row["request"]["Asin"]: row for row in entries or []}
		return {"responses": [known.get(asin, offer_entry(asin, buy_box=500)) for asin in asked]}

	client.post.side_effect = post
	return search, patch("sales_engine.match.SpApiClient", return_value=client), client


def make_candidate(key, title="Silicone spatula set", **fields):
	return frappe.get_doc({"doctype": "Sales Product", "status": "Candidate", "source_path": "Supply-led", "ng_product_id": f"P{key}", "ng_variant_id": f"S{key}", "ng_title": title, "candidate_on": today(), **fields}).insert(ignore_permissions=True).name


class TestMatch(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_match_test")
		frappe.get_doc({"doctype": "Amazon Marketplace", "name": MARKETPLACE, "marketplace_id": MARKETPLACE_ID, "domain": "amazon.in", "currency": "INR"}).db_insert()
		frappe.get_doc({"doctype": "Amazon Connection", "name": CONNECTION, "connection_id": CONNECTION, "primary_marketplace": MARKETPLACE}).db_insert()
		settings = frappe.get_single("Sales Engine Settings")
		settings.amazon_connection = CONNECTION
		settings.matches_per_candidate = 3
		settings.save(ignore_permissions=True)
		sleep = patch("sales_engine.match.time.sleep")
		self.sleep = sleep.start()
		self.addCleanup(sleep.stop)

	def tearDown(self):
		frappe.db.rollback(save_point="before_match_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")

	def test_a_candidate_gets_its_three_closest_listings(self):
		name = make_candidate("A")
		search, client, _ = amazon([hit("B0AAAAAAA1"), hit("B0AAAAAAA2"), hit("B0AAAAAAA3"), hit("B0AAAAAAA4")], [
			offer_entry("B0AAAAAAA1", buy_box=649, lowest=[640], offers=7),
			offer_entry("B0AAAAAAA2", buy_box=699, lowest=[690], offers=4),
			offer_entry("B0AAAAAAA3", buy_box=720, lowest=[710], offers=2),
		])
		with search, client:
			summary = match.run()
		doc = frappe.get_doc("Sales Product", name)
		self.assertEqual([(row.asin, row.buy_box_price, row.price, row.offer_count, row.offers_read) for row in doc.matches], [
			("B0AAAAAAA1", 649, 640, 7, 1),
			("B0AAAAAAA2", 699, 690, 4, 1),
			("B0AAAAAAA3", 720, 710, 2, 1),
		])
		self.assertEqual(doc.matches[0].title, "Silicone spatula set")
		self.assertEqual(doc.matches[0].image, "https://example.com/B0AAAAAAA1.jpg")
		self.assertEqual(str(doc.matched_on), today())
		self.assertEqual((summary["matched"], summary["asins"], summary["keepa_tokens"]), (1, 3, 0))

	def test_it_spends_no_keepa_tokens(self):
		make_candidate("A")
		search, client, _ = amazon([hit("B0AAAAAAA1")])
		with search, client, patch("alaiy_os_connector_keepa.keepa.product.get_products") as products, patch("alaiy_os_connector_keepa.keepa.trend_radar.scan") as scan:
			match.run()
		products.assert_not_called()
		scan.assert_not_called()

	def test_the_title_is_sent_as_comma_separated_keywords(self):
		make_candidate("A", title="Silicone Spatula, Set (3-Piece) silicone")
		search, client, _ = amazon([])
		with search as searched, client:
			match.run()
		self.assertEqual(searched.call_args.args[0], "silicone,spatula,set,3,piece")
		self.assertEqual(searched.call_args.kwargs["connection"], CONNECTION)
		self.assertEqual(searched.call_args.kwargs["page_size"], 3)

	def test_no_more_than_amazons_twenty_keywords_are_sent(self):
		make_candidate("A", title=" ".join(f"word{n}" for n in range(30)))
		search, client, _ = amazon([])
		with search as searched, client:
			match.run()
		self.assertEqual(len(searched.call_args.args[0].split(",")), 20)

	def test_the_offer_request_matches_amazons_batch_format(self):
		make_candidate("A")
		search, client_patch, client = amazon([hit("B0AAAAAAA1")])
		with search, client_patch:
			match.run()
		path = client.post.call_args.args[0]
		body = client.post.call_args.kwargs["body"]
		self.assertEqual(path, "/batches/products/pricing/v0/itemOffers")
		self.assertEqual(body["requests"], [{"uri": "/products/pricing/v0/items/B0AAAAAAA1/offers", "method": "GET", "MarketplaceId": MARKETPLACE_ID, "ItemCondition": "New", "CustomerType": "Consumer"}])

	def test_no_buy_box_keeps_the_lowest_new_offer(self):
		name = make_candidate("A")
		search, client, _ = amazon([hit("B0AAAAAAA1")], [offer_entry("B0AAAAAAA1", lowest=[610, 595], offers=2)])
		with search, client:
			match.run()
		row = frappe.get_doc("Sales Product", name).matches[0]
		self.assertEqual((row.buy_box_price, row.price, row.offers_read), (0, 595, 1))

	def test_a_used_buy_box_is_not_the_competitor(self):
		name = make_candidate("A")
		search, client, _ = amazon([hit("B0AAAAAAA1")], [offer_entry("B0AAAAAAA1", buy_box=200, buy_box_condition="Used", lowest=[610])])
		with search, client:
			match.run()
		self.assertEqual(frappe.get_doc("Sales Product", name).matches[0].buy_box_price, 0)

	def test_a_price_not_in_rupees_is_not_saved(self):
		name = make_candidate("A")
		search, client, _ = amazon([hit("B0AAAAAAA1")], [offer_entry("B0AAAAAAA1", buy_box=10, lowest=[9], currency="USD")])
		with search, client:
			match.run()
		row = frappe.get_doc("Sales Product", name).matches[0]
		self.assertEqual((row.buy_box_price, row.price), (0, 0))

	def test_an_asin_amazon_refused_is_marked_unread(self):
		name = make_candidate("A")
		search, client, _ = amazon([hit("B0AAAAAAA1")], [offer_entry("B0AAAAAAA1", status=404)])
		with search, client:
			match.run()
		row = frappe.get_doc("Sales Product", name).matches[0]
		self.assertEqual((row.asin, row.offers_read, row.offer_count), ("B0AAAAAAA1", 0, 0))

	def test_no_amazon_listing_is_recorded_and_not_searched_again(self):
		name = make_candidate("A")
		search, client, _ = amazon([])
		with search as searched, client:
			first = match.run()
			second = match.run()
		self.assertEqual(searched.call_count, 1)
		self.assertEqual(first["no_match"], 1)
		self.assertEqual(second["candidates"], 0)
		self.assertEqual(str(frappe.db.get_value("Sales Product", name, "matched_on")), today())

	def test_a_title_with_no_usable_keywords_is_not_searched(self):
		for key, title in (("A", "硅胶铲子"), ("B", "Sunglasses"), ("C", "")):
			make_candidate(key, title=title)
		search, client, _ = amazon([])
		with search as searched, client:
			summary = match.run()
		searched.assert_not_called()
		self.assertEqual(summary["no_keywords"], 3)

	def test_a_demand_led_candidate_is_not_searched(self):
		make_candidate("A", source_path="Demand-led")
		search, client, _ = amazon([hit("B0AAAAAAA1")])
		with search as searched, client:
			match.run()
		searched.assert_not_called()

	def test_only_candidates_are_matched(self):
		frappe.get_doc({"doctype": "Sales Product", "status": "Rejected", "source_path": "Supply-led", "ng_product_id": "PR", "ng_variant_id": "SR", "ng_title": "Silicone spatula set"}).insert(ignore_permissions=True)
		search, client, _ = amazon([hit("B0AAAAAAA1")])
		with search as searched, client:
			match.run()
		searched.assert_not_called()

	def test_offer_batches_stay_within_twenty_asins_and_are_paced(self):
		for n in range(7):
			make_candidate(n)
		counter = iter(range(100))
		search, client_patch, client = amazon(lambda *a, **k: [hit(f"B0{next(counter):08d}") for _ in range(3)])
		with search, client_patch:
			summary = match.run()
		sizes = [len(call.kwargs["body"]["requests"]) for call in client.post.call_args_list]
		self.assertEqual(sizes, [18, 3])
		self.sleep.assert_called_once_with(10)
		self.assertEqual(summary["matched"], 7)

	def test_an_asin_shared_by_two_candidates_is_read_once(self):
		first, second = make_candidate("A"), make_candidate("B")
		search, client_patch, client = amazon([hit("B0AAAAAAA1")], [offer_entry("B0AAAAAAA1", buy_box=649)])
		with search, client_patch:
			summary = match.run()
		self.assertEqual(len(client.post.call_args.kwargs["body"]["requests"]), 1)
		self.assertEqual(summary["asins"], 1)
		for name in (first, second):
			self.assertEqual(frappe.get_doc("Sales Product", name).matches[0].buy_box_price, 649)

	def test_a_bad_search_for_one_candidate_does_not_stop_the_others(self):
		bad, good = make_candidate("A", title="bad title"), make_candidate("B", title="good title")

		def searched(query, **kwargs):
			if query == "bad,title":
				raise SpApiError("Invalid input", status_code=400)
			return [hit("B0AAAAAAA1")]

		search, client, _ = amazon(searched)
		with search, client:
			summary = match.run()
		self.assertIsNone(frappe.db.get_value("Sales Product", bad, "matched_on"))
		self.assertEqual(len(frappe.get_doc("Sales Product", good).matches), 1)
		self.assertEqual(summary["errors"], [f"{bad}: Invalid input"])

	def test_an_amazon_outage_stops_the_run_and_saves_nothing_false(self):
		name = make_candidate("A")
		search = patch("sales_engine.match.listings.search_catalog", side_effect=SpApiError("Service unavailable", status_code=503))
		_, client, _ = amazon([])
		with search, client:
			summary = match.run()
		self.assertEqual(summary["stopped"], "Amazon: Service unavailable")
		self.assertIsNone(frappe.db.get_value("Sales Product", name, "matched_on"))

	def test_a_refused_login_stops_the_run(self):
		make_candidate("A")
		search = patch("sales_engine.match.listings.search_catalog", side_effect=frappe.ValidationError("The app lacks the Catalog role"))
		_, client, _ = amazon([])
		with search as searched, client:
			make_candidate("B")
			summary = match.run()
		self.assertEqual(searched.call_count, 1)
		self.assertEqual(summary["stopped"], "Amazon: The app lacks the Catalog role")

	def test_a_failed_offer_read_leaves_the_candidates_for_the_next_run(self):
		name = make_candidate("A")
		search, client_patch, client = amazon([hit("B0AAAAAAA1")])
		client.post.side_effect = SpApiError("Service unavailable", status_code=503)
		with search, client_patch:
			summary = match.run()
		self.assertEqual(summary["stopped"], "Amazon: Service unavailable")
		doc = frappe.get_doc("Sales Product", name)
		self.assertEqual((doc.matched_on, len(doc.matches)), (None, 0))

	def test_an_empty_setting_stops_the_run(self):
		make_candidate("A")
		for field in ("amazon_connection", "matches_per_candidate"):
			settings = frappe.get_single("Sales Engine Settings")
			kept = settings.get(field)
			settings.set(field, None)
			settings.save(ignore_permissions=True)
			search, client, _ = amazon([hit("B0AAAAAAA1")])
			with search as searched, client:
				summary = match.run()
			searched.assert_not_called()
			self.assertEqual(summary["stopped"], f"not set: {field}")
			settings = frappe.get_single("Sales Engine Settings")
			settings.set(field, kept)
			settings.save(ignore_permissions=True)

	def test_a_connection_missing_from_this_site_stops_the_run(self):
		make_candidate("A")
		settings = frappe.get_single("Sales Engine Settings")
		settings.amazon_connection = "_test-se-no-such-connection"
		settings.save(ignore_permissions=True)
		search, client, _ = amazon([hit("B0AAAAAAA1")])
		with search as searched, client:
			summary = match.run()
		searched.assert_not_called()
		self.assertEqual(summary["stopped"], "no Amazon connection _test-se-no-such-connection")

	def test_the_run_is_recorded(self):
		make_candidate("A")
		search, client, _ = amazon([hit("B0AAAAAAA1")])
		with search, client:
			match.run()
		name = frappe.get_all("Sales Engine Run", filters={"kind": "match"}, order_by="creation desc", limit=1, pluck="name")[0]
		recorded = json.loads(frappe.db.get_value("Sales Engine Run", name, "summary"))
		self.assertEqual((recorded["candidates"], recorded["matched"], recorded["keepa_tokens"]), (1, 1, 0))

	def test_a_product_coming_back_after_rejection_is_matched_again(self):
		from sales_engine import find

		name = make_candidate("A", customer=None)
		doc = frappe.get_doc("Sales Product", name)
		doc.append("matches", {"asin": "B0OLDOLD01"})
		doc.matched_on = today()
		doc.status = "Rejected"
		doc.save(ignore_permissions=True)
		frappe.db.set_value("Sales Product", name, "rejected_on", "2026-01-01")
		limits = frappe._dict(min_ng_price=100, max_ng_price=900, repropose_days=60)
		product = {"product_id": "PA", "sku_id": "SA", "title": "Silicone spatula set", "product_cost": 500, "currency": "INR", "month_sold": 10, "image_url": None}
		self.assertEqual(find.add_candidate(product, "Kitchen", None, limits), "added")
		doc = frappe.get_doc("Sales Product", name)
		self.assertEqual((doc.status, doc.matched_on, len(doc.matches)), ("Candidate", None, 0))
