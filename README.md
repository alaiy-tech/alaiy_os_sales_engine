## Sales Engine

The merchant agent for Alaiy Commerce OS: a back-office assistant for store staff, built on Anthropic's open
commerce-agents blueprint and run through LangChain. Installed on top of `alaiy_os`.

- **Chat:** `/sales-engine` (System Manager or OS Manager).
- **Pipeline:** `/sales-engine-pipeline`: every stage left to right with its numbers, the latest runs, and every
  setting. Saving settings needs System Manager.
- **API:** `POST /api/method/sales_engine.api.<skill>` with `message` and an optional `session_id`. The skills are
  `performance_insights`, `catalog_listings`, `inventory_operations`, `pricing_promotions` and `marketing_campaigns`.
  Use `chat` to let the agent pick the skill. `changes`, `approve_change` and `discard_change` run the approval queue.
- **Data:** **Amazon**, read-only. The backend reads the `alaiy_os_connector_amazon_sp_api` connector's tables (listings,
  orders, FBA stock) on the production site over its REST API, using the production URL, API key and Amazon connection
  set on the pipeline page. Nothing is copied here and nothing there changes. Campaigns are off: they're the Amazon Ads API.

### Settings

Everything is set on the pipeline page and stored in the **Sales Engine Settings** single DocType: the Anthropic API
key, the refusal fallback, and every `MerchantAgentConfig` value. The
code has no fallback values of its own. A value not saved there is the agent library's own.

Every turn is logged as a **Sales Engine Run** row.

### Layout

| Path | What |
|---|---|
| `sales_engine/vendor/` | `commerce_common` and `merchant_agent`, vendored from anthropics/commerce-agents (Apache-2.0) |
| `sales_engine/merchant/runtime.py` | The LangChain turn loop |
| `sales_engine/merchant/__init__.py` | Settings, the agent, sessions |
| `sales_engine/merchant/amazon_backend.py` | Read-only Amazon `MerchantBackend` over the SP-API connector's tables |
| `sales_engine/merchant/skills/` | The five skills |
| `sales_engine/pipeline.py` | The pipeline graph, which stage owns which setting, tracking numbers |
| `sales_engine/api.py` | The HTTP API |
| `sales_engine/www/` | The chat page and the pipeline page |
| `sales_engine/sales_engine/doctype/` | Sales Engine Settings, Sales Engine Run |

### License

agpl-3.0. Vendored code is Apache-2.0, see `sales_engine/vendor/LICENSE-commerce-agents`.
