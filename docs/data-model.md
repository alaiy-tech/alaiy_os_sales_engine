# What data the merchant agent needs

The agent reads and writes through one interface, `MerchantBackend`
(`sales_engine/vendor/merchant_agent/backend.py`). Today `AmazonMerchantBackend` answers it,
read-only, from the Amazon SP-API connector's tables. These are the tables a full backend needs,
grouped by skill. Types are
Frappe field types. **Computed** means work it out from other tables at read time and don't
store it.

## Shared by every skill

### Listing (one row per product, and one per variant)

| Field | Type | Required | Notes |
|---|---|---|---|
| listing_id | Data (name) | yes | The id the agent quotes. Each variant has its own. |
| title | Data | yes | |
| status | Select: active, paused, draft, out_of_stock | yes | Pause and activate write this. |
| price | Currency | yes | Current selling price. Variants are priced one by one. |
| currency | Link: Currency | yes | |
| stock | Int | yes | Units on hand. For a product with variants, the sum of its variants. |
| category | Link: Category | no | |
| variant_of | Link: Listing | no | The parent product, set on a variant. |
| image_url | Data | no | |
| short_description | Small Text | no | |
| long_description | Text | no | |
| unit_cost | Currency | no | Without it, margin is reported as unknown, never guessed. |
| min_price | Currency | no | The price floor. |
| min_price_basis | Select: cost, policy | no | Whether the floor comes from cost or a store rule. |
| max_price | Currency | no | |
| reorder_threshold | Int | no | Stock at or below this raises a low-stock alert. |
| tax_category | Data | no | Protected: the agent can never change it. |
| compliance_notes | Text | no | Protected. |
| price_last_changed | Date | no | |

Child tables:

| Table | Fields | Notes |
|---|---|---|
| Listing Attribute | listing, attribute, value | material, size, capacity… |
| Listing Option Value | listing, option, value | On a variant: e.g. colour = indigo. A parent's options are the set of its variants' values. |
| Listing Review | listing, snippet, rating, created_on | Customer-written text. The agent quotes it as evidence and never turns it into a claim. |

### Sales Engine Change (every write the agent proposes)

| Field | Type | Notes |
|---|---|---|
| change_id | Data (name) | |
| kind | Select: listing_update, price_update, inventory_action, promotion, campaign | |
| status | Select: staged, applied, discarded | Only `staged` can be applied or discarded. |
| summary | Data (200) | |
| created_on, created_by, created_by_kind | Datetime, Link: User, Select: operator, agent | |
| applied_on, applied_by | Datetime, Link: User | Always a person. |
| discarded_on, discarded_by, discarded_by_kind | Datetime, Link: User, Select | |
| currency | Link: Currency | |
| margin_before_pct, margin_after_pct, margin_impact | Percent, Percent, Currency | Single-listing price moves only. Empty when cost is unknown. |
| guardrail_notes | Small Text | |
| payload | JSON | What to write when the change is applied. |

Child **Sales Engine Change Item**: target (a listing or campaign id), field, before, after (JSON). This is the before/after diff the operator approves.

### Sales Engine Settings (single, the guardrails)

| Field | Default | Notes |
|---|---|---|
| max_items_per_change | 25 | |
| max_price_delta_pct | 20 | Largest permanent price move. |
| max_promotion_discount_pct | 50 | |
| max_restock_quantity | 500 | |
| max_campaign_budget | 50,000 | |
| max_listing_field_chars | 2,000 | |
| protected_fields | listing_id, currency, tax_category, compliance_notes | |

### Store Profile (single)

store name, currency, timezone, and a **Data Limitation** child table (source ≤ 40 chars, note ≤ 140): one row per thing the store can't supply, such as "no traffic data". When an answer depends on one, the agent states the gap instead of reporting zero.

## performance-insights

Explains why a number moved, which segment drove it, and progress against a goal.

| Table | Fields | Notes |
|---|---|---|
| Order Line | order_id, order_date (Date), listing_id, category, quantity, net_amount, currency, channel, customer, status | The fact table everything else is computed from. Category is copied onto each line so segment queries are cheap. Exclude cancelled orders. |
| Daily Traffic | date, sessions, channel (optional) | Without it, traffic and conversion come back as "not available". |
| Merchant Goal (later) | metric, target, period_start, period_end, segment | Goals the operator states. Only needed when agent memory is turned on. |

**Computed:** the business snapshot (sales, orders, traffic, conversion rate, average order value, % change on the previous period, alert counts) and metric series by day or week, store-wide or per category or listing. Metrics: `sales`, `orders`, `units`, `traffic`, `conversion_rate`, `average_order_value`.

**Also reads:** Listing pricing fields, Campaign, inventory alerts, pending changes.

## catalog-listings

Titles, descriptions, attributes, categories, content audits and bulk fixes.

| Table | Fields | Notes |
|---|---|---|
| Category | name, parent_category | The agent moves a listing only to a category that exists. |
| Category Required Attribute | category, attribute | Drives `missing_attributes` and `content_quality`. |
| Return Line | order_id, listing_id, quantity, reason, returned_on | For `return_rate_pct`. Inventory operations uses it too. |

**Uses:** Listing content fields, Listing Attribute, Listing Review.
**Computed:** missing_attributes (required minus present), content_quality (unless you store it), sales_last_30d, return_rate_pct.
**Writes, after approval:** title, short_description, long_description, category, attributes, image_url.

## inventory-operations

Stock alerts, restocks and pauses, order problems, and the daily briefing.

| Table | Fields | Notes |
|---|---|---|
| Order Issue | issue_id, order_id, kind (Select: delayed, return_spike, buyer_message, damaged), summary, listing_id, buyer_message_excerpt, opened_on, status (open, resolved) | The agent sees only open issues. The buyer message is customer text. |

**Uses:** Listing stock, reorder_threshold and status; Order Line; Return Line.
**Computed alerts:**
- **low_stock:** stock ≤ reorder_threshold.
- **slow_mover:** very few sales in 30 days while stock is on hand.
- **days_of_cover:** stock ÷ (30-day sales ÷ 30).
- **storefront_visible:** active and stock above zero.

**Writes, after approval:** restock (adds stock; on ERPNext this becomes a Stock Entry or Purchase Order), pause, activate.

## pricing-promotions

Price changes and promotions inside the guardrails, with the margin shown before anything is staged.

| Table | Fields | Notes |
|---|---|---|
| Price History | listing_id, old_price, new_price, changed_on, change_id | Supplies `price_last_changed` and the before/after of every move. |
| Promotion | name (80), discount_pct (−90 to 90; negative raises the price), starts, ends, nights (optional weekdays), status, change_id | |
| Promotion Item | promotion, listing_id | |

**Uses:** Listing price, unit_cost, min_price, min_price_basis, max_price; Settings caps.
**Computed:** margin_pct = (price − cost) ÷ price; demand_signal (rising, steady or falling) from the last 14 days of sales against the 14 before.
**Writes, after approval:** price update (base price from now on), promotion (price change for a date range).

## marketing-campaigns

Campaign drafts, copy and budget changes, and reviews of how campaigns did.

| Table | Fields | Notes |
|---|---|---|
| Campaign | campaign_id, name (80), status (Select: draft, active, paused, ended), objective (200), audience (300), channel, budget, spend, revenue, currency, starts, ends, copy_text (600) | Spend and revenue stay empty when the channel doesn't report them. Zero means the channel reported zero. Revenue is what the channel claims it drove. |
| Campaign Daily Stat (optional) | campaign, date, spend, attributed_revenue, orders | For reading results over time. |

**Uses:** Listing, for product facts in copy.
**Writes, after approval:** a new draft, a copy change, or a budget change. Sending and spending happen in the campaign tool.

## What ERPNext on this site already has

These can feed a backend without new tables. They're a starting point to check, not a final mapping.

| Agent needs | ERPNext candidate |
|---|---|
| Listing, variants, attributes | Item (`variant_of`, `has_variants`), Item Variant Attribute |
| price | Item Price (selling price list) |
| stock, reorder_threshold | Bin (`actual_qty`), Item Reorder |
| unit_cost | Bin or Stock Ledger valuation rate |
| Order Line, Return Line | Sales Invoice Item (`is_return` on the invoice) |
| Promotion | Pricing Rule |
| Category | Item Group |
