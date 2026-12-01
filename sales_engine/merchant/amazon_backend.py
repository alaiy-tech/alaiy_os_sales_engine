from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any
from urllib.parse import quote

import frappe
from alaiy_os_commerce import catalogue_api, nayaglobal_prices
from alaiy_os_commerce.pricing import get_item_rate
from alaiy_os_commerce.team_access import is_staff
from alaiy_os_connector_amazon_sp_api import api as amazon_api
from alaiy_os_connector_amazon_sp_api.spapi.auth import LwaError
from alaiy_os_connector_amazon_sp_api.spapi.client import SpApiError

from sales_engine.proposals import create, decide, queue, sources
from sales_engine.sourcing.common import NotSet, required, retailer
from sales_engine.sourcing import price
from sales_engine.sourcing.pull import gate_filters, supplier_rows
from sales_engine.vendor.commerce_common.fencing import truncate_display
from sales_engine.vendor.merchant_agent import (
	ActorKind,
	AlertCounts,
	BusinessSnapshot,
	Campaign,
	CampaignDraft,
	ChangeItem,
	ChangeKind,
	ChangeNotApplicable,
	ChangeStatus,
	GuardrailViolation,
	InventoryActionItem,
	InventoryAlert,
	Listing,
	ListingDetails,
	ListingFilters,
	MerchantAgentConfig,
	MerchantBackend,
	MerchantSessionContext,
	MetricPoint,
	MetricSeries,
	OrderIssue,
	PriceUpdateItem,
	PricingContext,
	PromotionDraft,
	StagedChange,
)
from sales_engine.vendor.merchant_agent.changes import check_guardrails

NOT_BUILT = (
	"Sales Engine doesn't make promotions or campaigns yet. Tell the operator exactly what "
	"you would change and why, and that they can make it in Seller Central for now."
)
PROPOSAL = "Sales Engine Proposal"
NO_RETAILER_PRICE = f"no {nayaglobal_prices.INDIA} price"
PROPOSAL_FIELDS = ["name", "change_id", "kind", "status", "decider_role", "customer", "sku", "payload", "owner", "creation", "error"]
CHANGE_KIND = {
	"price_change": ChangeKind.PRICE_UPDATE,
	"pause": ChangeKind.INVENTORY_ACTION,
	"resume": ChangeKind.INVENTORY_ACTION,
	"restock_po": ChangeKind.INVENTORY_ACTION,
	"publish_listing": ChangeKind.LISTING_UPDATE,
}
ACTION_KIND = {"pause": "pause", "activate": "resume", "restock": "restock_po"}
# Orders that never became sales; left out of every figure.
NOT_SALES = ["Canceled", "Unfulfillable"]
# Orders still waiting to ship.
OPEN_STATUSES = ["Unshipped", "PartiallyShipped"]
STATUS = {"active": "active", "inactive": "paused", "suppressed": "paused", "incomplete": "draft", "pending": "draft"}
METRICS = ("sales", "orders", "units", "average_order_value")
HISTORY_METRICS = ("cancellations", "cancellation_rate", "returns", "return_rate", "amazon_fees", "margin", "buy_box_pct")
NAMED_PERIODS = {"this_week": 7, "last_week": 7, "this_month": 30, "last_month": 30}
PERIOD_UNITS = {"day": 1, "week": 7, "month": 30}


def _pct_change(now: float, before: float) -> float | None:
	return round((now - before) / before * 100, 1) if before else None


def _period(period: str | None, today: date, default_days: int) -> tuple[date, date]:
	text = (period or f"last_{default_days}_days").lower().replace(" ", "_")
	dates = [date.fromisoformat(found) for found in re.findall(r"\d{4}-\d{2}-\d{2}", text)]
	if dates:
		return min(dates), max(dates) + timedelta(days=1)
	if text in NAMED_PERIODS:
		return today - timedelta(days=NAMED_PERIODS[text]), today
	match = re.fullmatch(r"(?:last_)?(\d+)_?(day|week|month)s?", text)
	if not match:
		raise ValueError(f"Can't read period {period!r}. Use last_N_days, last_N_weeks, last_N_months or YYYY-MM-DD to YYYY-MM-DD.")
	return today - timedelta(days=int(match[1]) * PERIOD_UNITS[match[2]]), today


def retailer_price(product):
	prices, reasons = [], []
	for values in map(frappe._dict, supplier_rows(product)):
		if reason := price.not_enough_data(values):
			reasons.append(reason)
			continue
		try:
			prices.append(price.formula(values)["sva"])
		except NotSet as error:
			reasons.append(str(error))
	if prices:
		return price.whole_rupees(min(prices)), None
	return None, "; ".join(dict.fromkeys(reasons))


class AmazonMerchantBackend(MerchantBackend):
	"""Reads the Amazon SP-API connector's tables on this site. Callers are role-checked in
	sales_engine.api, so table reads don't depend on each role's Amazon permissions."""

	def __init__(self, config: MerchantAgentConfig):
		self._config = config
		self._today = frappe.utils.getdate()
		doc = frappe.get_cached_doc("Sales Engine Settings")
		if not doc.store_connection:
			frappe.throw("not set: store_connection")
		self._conn = doc.store_connection
		# SP-API: GET /sellers/v1/marketplaceParticipations (Sellers API) returns the
		# connection's marketplaces with countryCode, domainName and defaultCurrencyCode.
		marketplace = frappe.get_doc("Amazon Marketplace", frappe.get_doc("Amazon Connection", self._conn).primary_marketplace)
		self._marketplace = {"domain": marketplace.domain, "currency": marketplace.currency}
		self._rows: dict[str, dict[str, Any]] | None = None
		self._sales_cache: dict[tuple, list[dict[str, Any]]] = {}

	def _listings(self) -> dict[str, dict[str, Any]]:
		"""Every sellable listing on the connection, keyed by SKU, summary fields only.
		Variation parents are left out: they carry no price or stock of their own. Content
		(description, bullets, images, keywords) is read per listing in ``get_listing``."""
		if self._rows is not None:
			return self._rows
		# SP-API: GET /listings/2021-08-01/items/{sellerId}?marketplaceIds={id}
		#   &includedData=summaries,offers,fulfillmentAvailability (searchListingsItems)
		rows = frappe.get_all(
			"Amazon Product Listing",
			filters={"connection": self._conn, "is_variation_parent": 0},
			fields=["sku", "title", "asin", "brand", "product", "product_type", "listing_status", "fulfillment_channel",
					"price", "currency", "quantity", "condition", "amazon_category_l1", "amazon_category_l3", "last_published_at", "parent_listing"],
		)
		fba: dict[str, int] = {}
		# SP-API: GET /fba/inventory/v1/summaries?granularityType=Marketplace&granularityId={id}
		#   &marketplaceIds={id}&details=true (FBA Inventory API, getInventorySummaries)
		for f in frappe.get_all("Amazon FBA Inventory", filters={"connection": self._conn}, fields=["seller_sku", "fulfillable_qty"]):
			fba[f["seller_sku"]] = fba.get(f["seller_sku"], 0) + (f["fulfillable_qty"] or 0)
		items = sorted({r["product"] for r in rows if r["product"]})
		cost: dict[str, float | None] = {}
		sourced: set[str] = set()
		reorder: dict[str, int] = {}
		if items:
			# ERPNext, not Amazon: SP-API has no cost or reorder level.
			cost = self._item_costs(items)
			sourced = set(frappe.get_all("Item", filters={"name": ["in", items], "supplier": ["is", "set"]}, pluck="name"))
			for r in frappe.get_all("Item Reorder", filters={"parent": ["in", items]}, fields=["parent", "warehouse_reorder_level"]):
				reorder[r["parent"]] = max(reorder.get(r["parent"], 0), int(r["warehouse_reorder_level"] or 0))

		self._rows = {}
		for r in rows:
			fba_sku = r["fulfillment_channel"] == "AMAZON"
			stock = fba.get(r["sku"], 0) if fba_sku else int(r["quantity"] or 0)
			status = STATUS.get(r["listing_status"] or "", "draft")
			if status == "active" and stock <= 0:
				status = "out_of_stock"
			self._rows[r["sku"]] = {
				"listing_id": r["sku"],
				"title": (r["title"] or r["sku"]).strip(),
				"status": status,
				"price": float(r["price"] or 0),
				"currency": r["currency"] or self._marketplace["currency"],
				"stock": stock,
				# Level 1 is the department (Pet Supplies, Home & Kitchen); level 2 is Amazon's
				# "Categories" root on every row, so it is skipped.
				"category": r["amazon_category_l1"],
				"attributes": {k: v for k, v in (
					("asin", r["asin"]), ("url", self._product_url(r["asin"])),
					("seller_central_url", self._seller_central_url(r["sku"])), ("brand", r["brand"]), ("product_type", r["product_type"]),
					("subcategory", r["amazon_category_l3"]),
					("condition", r["condition"]), ("fulfilment", "FBA" if fba_sku else "self-ship"),
					("unit_cost", NO_RETAILER_PRICE if r["product"] in sourced and cost.get(r["product"]) is None else None),
				) if v},
				"unit_cost": cost.get(r["product"]),
				"reorder_level": reorder.get(r["product"]) or None,
				"last_published_at": r["last_published_at"],
				"family": r["parent_listing"],
			}
		return self._rows

	def _product_url(self, asin: str | None) -> str | None:
		"""The listing's page on the marketplace, e.g. https://www.amazon.in/dp/B0HMR2ZJHT."""
		if not asin:
			return None
		host = self._marketplace["domain"].removeprefix("https://").removeprefix("http://").strip("/")
		return f"https://{host if host.startswith('www.') else 'www.' + host}/dp/{asin}"

	def _seller_central_url(self, sku: str) -> str:
		"""The SKU in Seller Central's inventory, e.g. https://sellercentral.amazon.in/myinventory/
		inventory?searchField=all&searchTerm=4615606032661. It opens even when the public page
		doesn't exist (a deactivated or suppressed listing)."""
		host = self._marketplace["domain"].removeprefix("https://").removeprefix("http://").strip("/").removeprefix("www.")
		return f"https://sellercentral.{host}/myinventory/inventory?fulfilledBy=all&searchField=all&searchTerm={quote(sku)}"

	def _sales(self, start: date, end: date) -> list[dict[str, Any]]:
		"""Order lines on the connection with start <= order date < end, cancelled and
		unfulfillable orders left out. Each line carries its SKU and the listing's category."""
		key = (start, end)
		if key in self._sales_cache:
			return self._sales_cache[key]
		# SP-API: GET /orders/v0/orders?MarketplaceIds={id}&CreatedAfter={start}&CreatedBefore={end}
		#   then GET /orders/v0/orders/{orderId}/orderItems for SellerSKU, QuantityOrdered and
		#   ItemPrice (Orders API). For long ranges, the Reports API's
		#   GET_FLAT_FILE_ALL_ORDERS_DATA_BY_ORDER_DATE_GENERAL report returns the same in one file.
		lines = frappe.get_all(
			"Sales Order",
			filters=[["amazon_connection", "=", self._conn], ["docstatus", "<", 2],
					 ["amazon_order_status", "not in", NOT_SALES],
					 ["transaction_date", ">=", str(start)], ["transaction_date", "<", str(end)]],
			fields=["name as order_id", "transaction_date as day", "`tabSales Order Item`.amazon_seller_sku as sku",
					"`tabSales Order Item`.qty as units", "`tabSales Order Item`.amount as revenue"],
		)
		listings = self._listings()
		for line in lines:
			line["day"] = frappe.utils.getdate(line["day"])
			line["category"] = (listings.get(line["sku"]) or {}).get("category")
		self._sales_cache[key] = lines
		return lines

	def _window(self, days: int, offset: int = 0) -> tuple[date, date]:
		end = self._today - timedelta(days=offset)
		return end - timedelta(days=days), end

	def _units(self, sku: str, days: int, offset: int = 0) -> int:
		start, end = self._window(days, offset)
		return int(sum(line["units"] for line in self._sales(start, end) if line["sku"] == sku))

	# -- performance ---------------------------------------------------------------------

	async def get_business_snapshot(self, session: MerchantSessionContext, period: str | None = None) -> BusinessSnapshot:
		now_start, now_end = _period(period, self._today, 7)
		was_start, was_end = now_start - (now_end - now_start), now_start
		now, was = self._sales(now_start, now_end), self._sales(was_start, was_end)
		sales, was_sales = float(sum(line["revenue"] for line in now)), float(sum(line["revenue"] for line in was))
		orders, was_orders = len({line["order_id"] for line in now}), len({line["order_id"] for line in was})
		alerts = await self.get_inventory_alerts(session)
		return BusinessSnapshot(
			period=f"{now_start} to {now_end - timedelta(days=1)}",
			compare_to=f"{was_start} to {was_end - timedelta(days=1)}",
			sales=round(sales, 2),
			orders=orders,
			average_order_value=round(sales / orders, 2) if orders else None,
			sales_change_pct=_pct_change(sales, was_sales),
			orders_change_pct=_pct_change(orders, was_orders),
			currency=self._marketplace["currency"],
			alerts=AlertCounts(
				low_stock=sum(a.kind == "low_stock" for a in alerts),
				slow_movers=sum(a.kind == "slow_mover" for a in alerts),
				order_issues=len(await self.get_order_issues(session)),
			),
			note="Amazon orders only; traffic and conversion need the Sales & Traffic report, not connected yet.",
		)

	async def query_metrics(
		self,
		session: MerchantSessionContext,
		metric: str,
		period: str | None = None,
		granularity: str = "day",
		segment: str | None = None,
	) -> MetricSeries:
		start, end = _period(period, self._today, 28)
		days = (end - start).days
		if metric in HISTORY_METRICS:
			return self._history(metric, start, end, granularity, segment)
		if metric not in METRICS:
			# SP-API: traffic would come from the Reports API's GET_SALES_AND_TRAFFIC_REPORT
			#   (POST /reports/2021-06-30/reports, then GET .../reports/{reportId} and
			#   GET .../documents/{reportDocumentId}): sessions, page views, unit session percentage.
			return MetricSeries(
				metric=metric, segment=segment, period=f"{start} to {end - timedelta(days=1)}",
				note="Not available. The store context lists available_metrics.",
			)
		lines = [line for line in self._sales(start, end) if not segment or segment in (line["sku"], line["category"])]
		points = []
		for offset in range(days):
			day = start + timedelta(days=offset)
			todays = [line for line in lines if line["day"] == day]
			revenue = float(sum(line["revenue"] for line in todays))
			orders = len({line["order_id"] for line in todays})
			value = {
				"sales": revenue,
				"orders": orders,
				"units": float(sum(line["units"] for line in todays)),
				"average_order_value": revenue / orders if orders else 0.0,
			}[metric]
			points.append(MetricPoint(date=day.isoformat(), value=round(value, 2)))
		if granularity == "week":
			weekly = []
			for i in range(0, len(points), 7):
				chunk = points[i : i + 7]
				total = sum(p.value for p in chunk)
				weekly.append(MetricPoint(date=chunk[0].date, value=round(total / len(chunk) if metric == "average_order_value" else total, 2)))
			points = weekly
		return MetricSeries(
			metric=metric,
			unit=self._marketplace["currency"] if metric in ("sales", "average_order_value") else None,
			granularity="week" if granularity == "week" else "day",
			period=f"{start} to {end - timedelta(days=1)}",
			segment=segment,
			points=points,
		)

	def _history(self, metric: str, start: date, end: date, granularity: str, segment: str | None) -> MetricSeries:
		period = f"{start} to {end - timedelta(days=1)}"
		if metric == "buy_box_pct":
			return self._buy_box(start, end, segment, period)

		def bucket(day: date) -> date:
			if granularity == "week":
				return start + timedelta(days=(day - start).days // 7 * 7)
			return day.replace(day=1) if granularity == "month" else day

		def in_segment(sku: str | None) -> bool:
			return not segment or segment in (sku, (self._listings().get(sku) or {}).get("category"))

		facts = {
			bucket(start + timedelta(days=offset)): {
				"orders": set(), "cancelled": set(), "units": 0.0, "revenue": 0.0, "returned": 0.0,
				"returned_from_orders": 0.0, "refunds": 0.0, "fees": 0.0, "cost": 0.0,
				"fee_unknown": False, "cost_unknown": False,
			}
			for offset in range((end - start).days)
		}
		lines = [line for line in self._order_lines(start, end) if in_segment(line["sku"])]
		order_day = {line["order_id"]: line["day"] for line in lines}
		for line in lines:
			row = facts[bucket(line["day"])]
			row["orders"].add(line["order_id"])
			if line["cancelled"]:
				row["cancelled"].add(line["order_id"])
			else:
				row["units"] += line["units"]
				row["revenue"] += line["revenue"]

		returns = self._store_returns(start)
		if returns is None and metric in ("returns", "return_rate", "margin"):
			return MetricSeries(metric=metric, segment=segment, period=period, note="No retailer owns this Amazon connection, so its returns can't be read.")
		returns = [row for row in returns or [] if in_segment(row["sku"])]
		never_imported = {row["order_id"] for row in returns if row["kind"] == "Cancellation"} - set(order_day)
		if never_imported:
			never_imported -= {
				row["amazon_order_id"] for row in frappe.get_all(
					"Sales Order", filters=[["amazon_order_id", "in", sorted(never_imported)]], fields=["amazon_order_id"],
				)
			}
		for item in returns:
			asked = frappe.utils.getdate(item["requested_at"])
			if item["kind"] == "Cancellation":
				if item["order_id"] in never_imported and asked < end:
					facts[bucket(asked)]["orders"].add(item["order_id"])
					facts[bucket(asked)]["cancelled"].add(item["order_id"])
				continue
			if asked < end:
				facts[bucket(asked)]["returned"] += item["qty"] or 0
			if item["order_id"] in order_day:
				row = facts[bucket(order_day[item["order_id"]])]
				row["returned_from_orders"] += item["qty"] or 0
				row["refunds"] += item["refunded_amount"] or 0

		estimates_failed = False
		if metric in ("amazon_fees", "margin"):
			sold = [line for line in lines if not line["cancelled"]]
			settled, estimates, estimates_failed = self._fees_per_unit(sold, start)
			costs = self._unit_costs(sorted({line["sku"] for line in sold})) if metric == "margin" else {}
			for line in sold:
				row = facts[bucket(line["day"])]
				fee = settled.get((line["order_id"], line["sku"]), estimates.get(line["sku"]))
				if fee is None:
					row["fee_unknown"] = True
				else:
					row["fees"] += fee * line["units"]
				if metric == "margin":
					if costs.get(line["sku"]) is None:
						row["cost_unknown"] = True
					else:
						row["cost"] += costs[line["sku"]] * line["units"]

		def value(row: dict[str, Any]) -> float | None:
			if metric == "cancellations":
				return len(row["cancelled"])
			if metric == "cancellation_rate":
				return len(row["cancelled"]) / len(row["orders"]) * 100 if row["orders"] else None
			if metric == "returns":
				return row["returned"]
			if metric == "return_rate":
				return row["returned_from_orders"] / row["units"] * 100 if row["units"] else None
			if row["fee_unknown"]:
				return None
			if metric == "amazon_fees":
				return row["fees"]
			return None if row["cost_unknown"] else row["revenue"] - row["refunds"] - row["fees"] - row["cost"]

		synced = max((str(item["synced_at"])[:10] for item in returns if item["synced_at"]), default="never")
		notes = {
			"returns": f"By request date. Returns last synced {synced}.",
			"return_rate": f"Returns on that day's orders; recent days can still rise. Returns last synced {synced}.",
			"amazon_fees": "Settled fees, else an estimate at today's price." if not estimates_failed else "Fee estimates failed, so unsettled days are left out.",
			"margin": "After refunds, Amazon fees and today's cost, before shipping. Days with an unknown fee or cost are left out.",
		}
		units = {"cancellation_rate": "%", "return_rate": "%", "amazon_fees": self._marketplace["currency"], "margin": self._marketplace["currency"]}
		points = [
			MetricPoint(date=day.isoformat(), value=round(result, 2))
			for day, row in sorted(facts.items())
			if (result := value(row)) is not None
		]
		return MetricSeries(
			metric=metric, unit=units.get(metric), granularity=granularity if granularity in ("week", "month") else "day",
			period=period, segment=segment, points=points, note=notes.get(metric),
		)

	def _order_lines(self, start: date, end: date) -> list[dict[str, Any]]:
		lines = frappe.get_all(
			"Sales Order",
			filters=[["amazon_connection", "=", self._conn], ["transaction_date", ">=", str(start)], ["transaction_date", "<", str(end)]],
			fields=["amazon_order_id as order_id", "transaction_date as day", "amazon_order_status as status", "docstatus",
					"`tabSales Order Item`.amazon_seller_sku as sku", "`tabSales Order Item`.qty as units",
					"`tabSales Order Item`.amount as revenue"],
		)
		for line in lines:
			line["day"] = frappe.utils.getdate(line["day"])
			line["cancelled"] = line["docstatus"] == 2 or line["status"] in NOT_SALES
		return lines

	def _store_owner(self) -> str | None:
		return frappe.db.get_value("Retailer Channel", {"marketplace": "Amazon", "connection": self._conn}, "customer")

	def _store_returns(self, start: date) -> list[dict[str, Any]] | None:
		owner = self._store_owner()
		if not owner:
			return None
		return frappe.get_all(
			"Marketplace Return",
			filters=[["marketplace", "=", "Amazon"], ["customer", "=", owner], ["requested_at", ">=", str(start)]],
			fields=["kind", "marketplace_order_id as order_id", "sku", "qty", "requested_at", "refunded_amount", "synced_at"],
		)

	def _fees_per_unit(self, sold: list[dict[str, Any]], start: date) -> tuple[dict, dict, bool]:
		settled: dict[tuple[str, str], float] = {}
		days = (self._today - start).days + 1
		for row in amazon_api.get_settled_fees(days=days, connection=self._conn)["by_sku_day"]:
			if row["units"]:
				for order_id in row["orders"]:
					settled.setdefault((order_id, row["sku"]), row["total_fee"] / row["units"])
		unsettled = sorted({line["sku"] for line in sold if (line["order_id"], line["sku"]) not in settled})
		if not unsettled:
			return settled, {}, False
		try:
			quotes = amazon_api.get_fee_estimates(skus=unsettled, connection=self._conn)["estimates"]
		except (SpApiError, LwaError):
			return settled, {}, True
		return settled, {sku: quote["total_fee"] for sku, quote in quotes.items() if "error" not in quote}, False

	def _item_costs(self, items: list[str]) -> dict[str, float | None]:
		costs = {}
		for item in frappe.get_all("Item", filters={"name": ["in", items]}, fields=["name", "supplier", "valuation_rate"]):
			if item["supplier"]:
				costs[item["name"]] = get_item_rate(nayaglobal_prices.INDIA, item["name"])
			else:
				costs[item["name"]] = float(item["valuation_rate"]) if item["valuation_rate"] else None
		return costs

	def _unit_costs(self, skus: list[str]) -> dict[str, float | None]:
		if not skus:
			return {}
		item_of = dict(frappe.get_all(
			"Amazon Product Listing",
			filters=[["connection", "=", self._conn], ["sku", "in", skus], ["product", "is", "set"]],
			fields=["sku", "product"],
			as_list=True,
		))
		costs = self._item_costs(sorted(set(item_of.values()))) if item_of else {}
		return {sku: costs.get(item_of.get(sku)) for sku in skus}

	def _buy_box(self, start: date, end: date, segment: str | None, period: str) -> MetricSeries:
		def unavailable(note: str) -> MetricSeries:
			return MetricSeries(metric="buy_box_pct", unit="%", segment=segment, period=period, note=note)

		asin = ((self._listings().get(segment) or {}).get("attributes") or {}).get("asin")
		if not asin:
			return unavailable("buy_box_pct needs one listing_id as the segment.")
		if end < self._today:
			return unavailable("Amazon's Buy Box share is only available for a period ending today.")
		result = amazon_api.get_buy_box_summary(asins=[asin], days=(self._today - start).days, connection=self._conn)
		share = (result["share"].get(asin) or {}).get("buy_box_pct")
		if share is None:
			return unavailable(f"No Buy Box share: {result['share_error']}"[:140] if result["share_error"] else "Amazon reported no Buy Box share for this period.")
		now = result["prices"].get(asin) or {}
		holder = {True: "us", False: "another seller"}.get(now.get("is_ours"), "nobody")
		return MetricSeries(
			metric="buy_box_pct", unit="%", period=period, segment=segment,
			points=[MetricPoint(date=(end - timedelta(days=1)).isoformat(), value=round(share, 2))],
			note=f"One share for the whole period. Held now by {holder} at {now.get('buy_box_price')} {now.get('currency') or ''}".strip()[:140],
		)

	async def get_campaign_performance(self, session: MerchantSessionContext, campaign_id: str | None = None) -> list[Campaign]:
		# Not SP-API: campaigns are the Amazon Ads API (POST /sp/campaigns/list and the
		# /reporting/reports endpoints), which needs its own app and login.
		return []

	# -- catalog -------------------------------------------------------------------------

	async def search_listings(
		self,
		session: MerchantSessionContext,
		query: str,
		filters: ListingFilters | None = None,
		limit: int = 8,
	) -> list[Listing]:
		words = [w for w in (query or "").lower().split() if w]
		rows = list(self._listings().values())
		if words:
			rows = [r for r in rows if all(
				w in f"{r['title']} {r['listing_id']} {r['category'] or ''} {r['attributes'].get('asin', '')}".lower()
				for w in words
			)]
		if filters:
			if filters.status:
				rows = [r for r in rows if r["status"] == filters.status]
			if filters.category:
				rows = [r for r in rows if r["category"] == filters.category]
			if filters.max_stock is not None:
				rows = [r for r in rows if r["stock"] <= filters.max_stock]
			order = {
				"sales_desc": (lambda r: -self._units(r["listing_id"], 30)),
				"stock_asc": (lambda r: r["stock"]),
				"price_desc": (lambda r: -r["price"]),
				"price_asc": (lambda r: r["price"]),
			}.get(filters.sort)
			if order:
				rows.sort(key=order)
		fields = ("listing_id", "title", "status", "price", "currency", "stock", "category")
		return [
			Listing(**{k: r[k] for k in fields}, attributes={k: r["attributes"][k] for k in ("asin", "url", "seller_central_url") if k in r["attributes"]})
			for r in rows[:limit]
		]

	async def get_listing(self, session: MerchantSessionContext, listing_id: str) -> ListingDetails | None:
		row = self._listings().get(listing_id)
		if row is None:
			return None
		# SP-API: GET /listings/2021-08-01/items/{sellerId}/{sku}?marketplaceIds={id}
		#   &includedData=summaries,attributes (getListingsItem): the description,
		#   bullet_point, generic_keyword and image locator attributes.
		doc = frappe.get_doc("Amazon Product Listing", listing_id).as_dict()
		bullets = [b["bullet"] for b in doc.get("bullet_points") or []]
		images = doc.get("images") or []
		main = next((i["image_url"] for i in images if i.get("is_main")), None) or (images[0]["image_url"] if images else None)
		description = frappe.utils.strip_html(doc.get("description") or "").strip() or None
		missing = [part for part, present in (
			("description", bool(description)),
			("bullet_points", len(bullets) >= 3),
			("main_image", bool(main)),
			("keywords", bool(doc.get("keywords"))),
		) if not present]
		text = "\n".join(f"- {b}" for b in bullets) + (f"\n\n{description}" if description else "") if bullets else description
		return ListingDetails(
			**{k: row[k] for k in ("listing_id", "title", "status", "price", "currency", "stock", "category", "attributes")},
			content_quality="good" if not missing else ("needs_work" if len(missing) <= 2 else "poor"),
			image_url=main,
			short_description=bullets[0] if bullets else None,
			long_description=text,
			missing_attributes=missing,
			sales_last_30d=self._units(listing_id, 30),
		)

	# -- inventory and orders ------------------------------------------------------------

	async def get_inventory_alerts(self, session: MerchantSessionContext) -> list[InventoryAlert]:
		"""Low stock: at or below the Item's reorder level, or sold out while still
		selling. Slow mover: active, stock on hand and nothing sold in 30 days."""
		start, end = self._window(30)
		sold_by_sku: dict[str, int] = {}
		for line in self._sales(start, end):
			sold_by_sku[line["sku"]] = sold_by_sku.get(line["sku"], 0) + int(line["units"])
		alerts = []
		for row in self._listings().values():
			if row["status"] in ("draft", "paused"):
				continue
			sold = sold_by_sku.get(row["listing_id"], 0)
			common = {
				"listing_id": row["listing_id"], "title": row["title"], "stock": row["stock"],
				"sales_last_30d": sold, "days_of_cover": round(row["stock"] / (sold / 30), 1) if sold else None,
				"storefront_visible": row["status"] == "active",
			}
			level = row["reorder_level"]
			if (level and row["stock"] <= level) or (row["stock"] <= 0 and sold):
				alerts.append(InventoryAlert(kind="low_stock", threshold=level, **common))
			elif row["stock"] > 0 and not sold:
				alerts.append(InventoryAlert(kind="slow_mover", **common))
		# Low stock first, then slow movers by the money tied up in them, so a long list
		# that gets cut short to fit the model's context keeps the ones that matter.
		price = {sku: row["price"] for sku, row in self._listings().items()}
		alerts.sort(key=lambda a: (a.kind != "low_stock", -a.stock * price[a.listing_id]))
		return alerts

	async def search_supplier_products(self, session: MerchantSessionContext, category_or_store: str, sort: str, page: int) -> dict[str, Any]:
		required(catalogue_api.settings(), "base_url", "api_key")
		if not category_or_store:
			return catalogue_api.categories_and_stores()
		listing = catalogue_api.categories_and_stores()
		stores = {row["id"] for row in listing["stores"]}
		categories = {row["id"] for row in listing["categories"]}
		if category_or_store not in categories | stores:
			raise ChangeNotApplicable(f"{category_or_store} is neither a NayaGlobal category nor a NayaGlobal store.")
		by = "store_id" if category_or_store in stores else "category_id"
		products, has_more = catalogue_api.list_products(by, category_or_store, gate_filters(frappe.get_single("Sourcing Gates")), page)
		staff = is_staff()
		rows = []
		for product in products:
			price_from, note = retailer_price(catalogue_api.detail(product["id"]))
			row = {
				"product_id": product["id"],
				"title": product["title"],
				"price_from_inr": price_from,
				"image": product["image_url"],
				"monthly_sales": product.get("monthly_sales"),
			}
			if note:
				row["price_note"] = note
			if staff:
				row["price"] = (product.get("price") or {}).get("amount")
				row["currency"] = (product.get("price") or {}).get("currency")
			rows.append(row)
		return {"products": rows, "has_more": has_more}

	async def get_order_issues(self, session: MerchantSessionContext) -> list[OrderIssue]:
		"""Late orders: still unshipped after their promised date."""
		# SP-API: GET /orders/v0/orders?MarketplaceIds={id}&OrderStatuses=Unshipped,PartiallyShipped
		#   (Orders API); each order's LatestShipDate is the promised date. Returns would come
		#   from the Reports API's GET_FBA_FULFILLMENT_CUSTOMER_RETURNS_DATA report.
		lines = frappe.get_all(
			"Sales Order", order_by="delivery_date asc",
			filters=[["amazon_connection", "=", self._conn], ["docstatus", "<", 2],
					 ["amazon_order_status", "in", OPEN_STATUSES], ["delivery_date", "<", str(self._today)]],
			fields=["amazon_order_id", "delivery_date", "creation", "`tabSales Order Item`.amazon_seller_sku as sku"],
		)
		issues: dict[str, OrderIssue] = {}
		for o in lines:
			if o["amazon_order_id"] in issues:
				continue
			due = frappe.utils.getdate(o["delivery_date"])
			issues[o["amazon_order_id"]] = OrderIssue(
				issue_id=f"late-{o['amazon_order_id']}",
				order_id=o["amazon_order_id"],
				kind="delayed",
				summary=f"Not shipped; promised by {due}, {(self._today - due).days} days late",
				listing_id=o["sku"],
				opened_at=o["creation"],
			)
		return list(issues.values())

	# -- pricing -------------------------------------------------------------------------

	async def get_pricing_context(self, session: MerchantSessionContext, listing_id: str) -> PricingContext | None:
		row = self._listings().get(listing_id)
		if row is None:
			return None
		recent, before = self._units(listing_id, 14), self._units(listing_id, 14, offset=14)
		signal = None
		if recent or before:
			signal = "rising" if recent > before * 1.15 else ("falling" if recent < before * 0.85 else "steady")
		cost, price = row["unit_cost"], row["price"]
		return PricingContext(
			listing_id=listing_id,
			current_price=price,
			currency=row["currency"],
			unit_cost=cost,
			# Before Amazon's fees. SP-API: POST /products/fees/v0/feesEstimate (Product Fees API,
			#   getMyFeesEstimates) gives the referral and FBA fees for a true margin.
			margin_pct=round((price - cost) / price * 100, 1) if cost and price else None,
			max_price_delta_pct=self._config.max_price_delta_pct,
			max_promotion_discount_pct=self._config.max_promotion_discount_pct,
			demand_signal=signal,
			last_changed=str(row["last_published_at"])[:10] if row["last_published_at"] else None,
		)

	# -- writes: every change is a Sales Engine Proposal ------------------------------------
	# A staged change is one proposal per SKU and kind, all sharing its change_id. Approving
	# queues the apply job, which writes through the Amazon connector (or saves the exact call
	# while live writes are off).

	def _skus(self, listing_id: str) -> list[str]:
		if listing_id in self._listings():
			return [listing_id]
		return [sku for sku, row in self._listings().items() if row.get("family") == listing_id] or [listing_id]

	def _items(self, kind: str, sku: str, payload: dict[str, Any]) -> list[ChangeItem]:
		# From the proposal alone: the panel re-reads every 5 s and must not load every listing.
		if kind == "price_change":
			return [ChangeItem(target=sku, field="price", before=payload.get("price_before"), after=payload.get("price"))]
		if kind == "pause":
			return [ChangeItem(target=sku, field="status", after="paused")]
		if kind == "resume":
			return [ChangeItem(target=sku, field="status", after="active")]
		if kind == "restock_po":
			return [ChangeItem(target=sku, field="restock", after=payload.get("quantity"))]
		return [ChangeItem(target=sku, field=name, after=value) for name, value in (payload.get("fields") or {}).items()]

	def _stage(self, session: MerchantSessionContext, kind: ChangeKind, planned: list[tuple[str, str, dict[str, Any]]], note: str | None) -> StagedChange:
		violations = check_guardrails(kind, [item for proposal_kind, sku, payload in planned for item in self._items(proposal_kind, sku, payload)], self._config)
		if violations:
			raise GuardrailViolation(violations)
		change_id = "chg-" + frappe.generate_hash(length=8)
		frappe.db.savepoint("chat_change")
		try:
			customer = retailer()
			for proposal_kind, sku, payload in planned:
				if proposal_kind == "restock_po":
					payload = sources.ng_payload(sku, payload["quantity"])
				create.create(proposal_kind, customer, "chat", payload, note, sku=sku, chat_session=session.session_id, change_id=change_id)
		except Exception as error:
			# All or nothing: a timeout on the third item leaves no proposals from the first two.
			frappe.db.rollback(save_point="chat_change")
			if isinstance(error, (frappe.ValidationError, NotSet)):
				raise ChangeNotApplicable(str(error)) from error
			raise
		return self.change(change_id, self.grouped({"change_id": change_id})[change_id])

	def grouped(self, filters: dict[str, Any]) -> dict[str, list[Any]]:
		groups: dict[str, list[Any]] = {}
		for proposal in frappe.get_all(PROPOSAL, {"change_id": ("is", "set"), **filters}, PROPOSAL_FIELDS, order_by="creation asc"):
			groups.setdefault(proposal.change_id, []).append(proposal)
		return groups

	def change(self, change_id: str, proposals: list[Any], notes: list[str] | None = None) -> StagedChange:
		statuses = {p.status for p in proposals}
		if "Open" in statuses:
			status = ChangeStatus.STAGED
		elif "Failed" in statuses:
			status = ChangeStatus.FAILED
		elif "Approved" in statuses:
			status = ChangeStatus.APPROVED
		elif statuses == {"Rejected"}:
			status = ChangeStatus.DISCARDED
		else:
			status = ChangeStatus.APPLIED
		return StagedChange(
			change_id=change_id,
			kind=CHANGE_KIND[proposals[0].kind],
			status=status,
			summary=truncate_display("; ".join(queue.words(p) for p in proposals), 200),
			items=[item for p in proposals for item in self._items(p.kind, p.sku, frappe.parse_json(p.payload or "{}"))],
			created_at=proposals[0].creation,
			created_by=proposals[0].owner,
			guardrail_notes=notes or [],
			currency=self._marketplace["currency"],
		)

	def _proposals(self, change_id: str) -> list[Any]:
		proposals = self.grouped({"change_id": change_id}).get(change_id)
		if not proposals:
			raise ChangeNotApplicable(f"no change with id {change_id!r}")
		return proposals

	async def stage_listing_update(self, session: MerchantSessionContext, listing_id: str, fields: dict[str, Any], note: str | None = None) -> StagedChange:
		if not all(frappe.db.get_value("Amazon Product Listing", sku, "asin") for sku in self._skus(listing_id)):
			raise ChangeNotApplicable("This listing is a draft with no ASIN; edit it on its draft page.")
		return self._stage(session, ChangeKind.LISTING_UPDATE, [("publish_listing", sku, {"fields": fields}) for sku in self._skus(listing_id)], note)

	async def stage_price_update(self, session: MerchantSessionContext, items: list[PriceUpdateItem], note: str | None = None) -> StagedChange:
		planned = [
			("price_change", sku, {"price": item.new_price, "price_before": (self._listings().get(sku) or {}).get("price")})
			for item in items for sku in self._skus(item.listing_id)
		]
		return self._stage(session, ChangeKind.PRICE_UPDATE, planned, note)

	async def stage_inventory_action(self, session: MerchantSessionContext, items: list[InventoryActionItem], note: str | None = None) -> StagedChange:
		planned = [
			(ACTION_KIND[item.action], sku, {"quantity": item.quantity} if item.action == "restock" else {})
			for item in items for sku in self._skus(item.listing_id)
		]
		return self._stage(session, ChangeKind.INVENTORY_ACTION, planned, note)

	async def stage_promotion(self, session: MerchantSessionContext, promotion: PromotionDraft) -> StagedChange:
		raise ChangeNotApplicable(NOT_BUILT)

	async def stage_campaign(self, session: MerchantSessionContext, campaign: CampaignDraft) -> StagedChange:
		raise ChangeNotApplicable(NOT_BUILT)

	async def get_pending_changes(self, session: MerchantSessionContext) -> list[StagedChange]:
		groups = self.grouped({"chat_session": session.session_id})
		return [self.change(change_id, proposals) for change_id, proposals in groups.items() if any(p.status == "Open" for p in proposals)]

	async def all_changes(self) -> list[StagedChange]:
		return [self.change(change_id, proposals) for change_id, proposals in self.grouped({}).items()]

	def _decide(self, session: MerchantSessionContext, change_id: str, action: str, reason: str | None) -> StagedChange:
		proposals = self._proposals(change_id)
		open_ = [p for p in proposals if p.status == "Open"]
		if not open_:
			raise ChangeNotApplicable(f"change {change_id} has nothing open to decide")
		decided, notes, waiting = 0, [], {}
		for p in open_:
			if not decide.may_decide(p.decider_role, p.customer, session.operator):
				waiting.setdefault(p.decider_role, []).append(p.sku)
				continue
			try:
				decide.decide(p.name, action, reason)
				decided += 1
			except frappe.ValidationError as error:
				notes.append(f"{p.sku}: {error}")
		if action == "approve":
			notes += [f"waiting for {role}: {', '.join(skus)}" for role, skus in waiting.items()]
		else:
			notes += [f"{', '.join(skus)} {'waits' if len(skus) == 1 else 'wait'} for {role}" for role, skus in waiting.items()]
		if not decided:
			raise ChangeNotApplicable("; ".join(notes))
		return self.change(change_id, self._proposals(change_id), notes)

	async def apply_change(self, session: MerchantSessionContext, change_id: str) -> StagedChange:
		return self._decide(session, change_id, "approve", None)

	async def discard_change(self, session: MerchantSessionContext, change_id: str, actor_kind: ActorKind = ActorKind.OPERATOR) -> StagedChange:
		return self._decide(session, change_id, "reject", "Discarded in chat")

	# -- context -------------------------------------------------------------------------

	async def get_merchant_context(self, session: MerchantSessionContext) -> dict[str, Any] | None:
		return {
			"store": self._config.brand_name,
			"channel": "Amazon",
			"marketplace": self._marketplace["domain"],
			"currency": self._marketplace["currency"],
			"default_period": "last_7_days",
			"available_metrics": [*METRICS, *HISTORY_METRICS],
			"limitations": [
				{"source": "changes", "note": "Changes are proposals: an approved change is applied by a background job; while live writes are off it saves the exact call instead of sending it."},
				{"source": "traffic", "note": "No sessions or conversion: the Sales & Traffic report isn't connected."},
				{"source": "campaigns", "note": "Amazon Ads isn't connected, so no campaign data."},
				{"source": "margin", "note": "get_pricing_context's margin is before Amazon fees. query_metrics margin includes fees and refunds, uses today's cost, and leaves out days with no known cost."},
				{"source": "buy box", "note": "buy_box_pct is one share for a period ending today, not a daily figure."},
				{"source": "content", "note": "Content quality is known per listing (get_listing), not in search results."},
				{"source": "messages", "note": "Buyer messages aren't read."},
			],
		}
