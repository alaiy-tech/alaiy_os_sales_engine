import frappe
from alaiy_os_commerce import channels
from alaiy_os_commerce.supplier_item import get_item_images
from alaiy_os_connector_amazon_sp_api import connections
from alaiy_os_connector_amazon_sp_api.spapi import listings, product_types
from frappe.utils import now_datetime

from sales_engine.listing import copy, images
from sales_engine.sourcing import amazon, claude
from sales_engine.sourcing.common import NotSet, required

NOT_APPLICABLE = [{"value": "not_applicable"}]
THEMES = {
	"color": "COLOR",
	"colour": "COLOR",
	"size": "SIZE",
	"dimensions": "SIZE",
	"fragrance": "SCENT",
	"fragrant type": "SCENT",
	"scent": "SCENT",
}


def label(n, variants):
	if not variants:
		return f"Photo {n}"
	return f"Photo {n} (variant{'s' if len(variants) > 1 else ''} {', '.join(variants)})"


def keyword_rows(text, limit=140):
	rows = []
	for word in (text or "").split():
		if rows and len(rows[-1]) + 1 + len(word) <= limit:
			rows[-1] += " " + word
		else:
			rows.append(word[:limit])
	return rows


def parent_sku(candidate):
	return channels.listing_sku(candidate.customer, candidate.offer_id)


def theme_of(name):
	return THEMES.get(name.strip().lower(), "STYLE")


def variation_theme(rows):
	names = list(dict.fromkeys(name for row in rows for name in frappe.parse_json(row.options or "{}")))
	if not names:
		raise ValueError("no variation theme: the variants have no options")
	themes = {theme_of(name) for name in names}
	if themes == {"SIZE", "COLOR"}:
		return "SIZE_COLOR"
	return themes.pop() if len(themes) == 1 else "STYLE"


def child_attributes(theme, options):
	values = {}
	for name, value in options.items():
		attribute = theme_of(name) if theme == "SIZE_COLOR" else theme
		values.setdefault(attribute.lower(), []).append(str(value))
	return {attribute: " / ".join(parts) for attribute, parts in values.items()}


def item_values(item):
	values = frappe.db.get_value("Item", item, ["item_name", "description", "bullet_points", "supplier_specs"], as_dict=True)
	return frappe._dict(
		title=values.item_name,
		description=values.description,
		bullet_points=values.bullet_points,
		specs=frappe.parse_json(values.supplier_specs),
		images=get_item_images(item),
	)


def queue(candidate):
	frappe.db.set_value("Sourcing Candidate", candidate, "listing_status", "Drafting")
	frappe.enqueue(
		"sales_engine.listing.draft.run",
		queue="long",
		candidate=candidate,
		job_id=f"listing-draft-{candidate}",
		deduplicate=True,
		enqueue_after_commit=True,
	)


def run(candidate):
	frappe.db.savepoint("listing_draft")
	log = {}
	try:
		_, log = draft(frappe.get_doc("Sourcing Candidate", candidate))
		values = {"listing_status": "Drafted", "listing_error": None}
	except Exception:
		frappe.db.rollback(save_point="listing_draft")
		frappe.log_error(f"Listing draft failed for {candidate}", frappe.get_traceback())
		values = {"listing_status": "Failed", "listing_error": frappe.get_traceback().strip().splitlines()[-1]}
	frappe.db.set_value("Sourcing Candidate", candidate, values)
	record(candidate, {"at": str(now_datetime()), "error": values["listing_error"], "skus": log})
	frappe.db.commit()


def record(candidate, run_log):
	runs = frappe.parse_json(frappe.db.get_value("Sourcing Candidate", candidate, "listing_runs") or "[]")
	runs.append(run_log)
	frappe.db.set_value("Sourcing Candidate", candidate, "listing_runs", frappe.as_json(runs))


def draft(candidate):
	settings = frappe.get_single("Sales Engine Settings")
	required(settings, "listing_model", "listing_max_tokens", "listing_max_images", "image_model", "store_connection", "request_timeout_s", "listing_brand", "listing_country_of_origin")
	gates = frappe.get_single("Sourcing Gates")
	required(gates, "fulfillment_channel")
	rows = [row for row in candidate.variants if row.new_listing and (row.kept if candidate.status == "Approved" else row.passed)]
	if not rows:
		raise ValueError(f"{candidate.name} has no variants to draft")
	unmade = [row.variant_id for row in rows if not row.item]
	if unmade:
		raise ValueError(f"variant {', '.join(unmade)} has no Item")
	sources = {row.variant_id: item_values(row.item) for row in rows}

	photos, by_url = [], {}
	for row in rows:
		own = (sources[row.variant_id].images or [])[:1]
		if not own:
			continue
		if own[0] in by_url:
			by_url[own[0]]["variants"].append(row.variant_id)
		else:
			by_url[own[0]] = {"url": own[0], "variants": [row.variant_id]}
			photos.append(by_url[own[0]])
	for row in rows:
		for url in (sources[row.variant_id].images or [])[1:]:
			if url not in by_url:
				by_url[url] = {"url": url, "variants": []}
				photos.append(by_url[url])
	unloaded = [p["url"] for p in photos if not claude.image_bytes(p["url"], settings.request_timeout_s)]
	photos = [p for p in photos if p["url"] not in unloaded][: settings.listing_max_images]

	first = sources[rows[0].variant_id]
	product = {
		"title": first.title,
		"description": first.description,
		"bullets": (first.bullet_points or "").splitlines(),
		"specs": first.specs,
		"brand": settings.listing_brand,
		"variants": [{"variant_id": row.variant_id, "options": frappe.parse_json(row.options or "{}")} for row in rows],
	}
	labels = [label(n, p["variants"]) for n, p in enumerate(photos, 1)]
	reply, problems = copy.write(product, list(zip(labels, [p["url"] for p in photos])))
	if not reply:
		raise ValueError("listing copy failed: " + "; ".join(problems))

	plan = {p.get("photo"): p for p in reply.get("photos") or [] if isinstance(p, dict)}
	mains, gallery, not_listable = {}, [], None
	photo_notes = [f"A photo could not be loaded and was left out: {url}" for url in unloaded]
	for n, photo in enumerate(photos, 1):
		entry = plan.get(n) or {}
		use, action = entry.get("use"), entry.get("action")
		if action == "brand_on_product" and not not_listable:
			not_listable = f"Not listable: another brand on the product (photo {n})"
		if use not in ("variant_main", "gallery"):
			continue
		main = use == "variant_main" and photo["variants"]
		asked = [images.WHITE] if main else []
		if action == "clean":
			asked.append("Remove: " + (entry.get("remove") or ""))
		image = {"url": photo["url"], "original_url": None}
		if asked:
			instruction = " ".join(asked)
			try:
				edited = images.edit(photo["url"], instruction, f"{candidate.name}-photo-{n}")
				ok, reason = images.check(photo["url"], edited, instruction)
			except NotSet:
				raise
			except Exception as e:
				frappe.log_error(f"Listing photo {n} failed for {candidate.name}", frappe.get_traceback())
				ok, reason = False, str(e)
			if not ok:
				photo_notes.append(f"Photo {n} dropped: {reason}")
				continue
			image = {"url": edited, "original_url": photo["url"]}
		if main:
			for variant_id in photo["variants"]:
				mains[variant_id] = image
		else:
			gallery.append(image)

	type_note = "No product type found"
	similar = next((row.similar_asin for row in rows if row.similar_asin), None)
	titles = reply.get("title_per_variant") or {}
	product_type = None
	with connections.using(settings.store_connection):
		if similar:
			items = amazon.read_items([similar])
			product_type = amazon.describe(items[0])["product_type"] if items else None
			if product_type:
				type_note = f"Product type from similar ASIN {similar}"
		if not product_type:
			suggested = product_types.suggest_product_types(titles.get(rows[0].variant_id) or first.title)
			if suggested:
				product_type = suggested[0]["product_type"]
				type_note = "Product type suggested by Amazon from the title"

	marketplace = frappe.db.get_value("Amazon Connection", settings.store_connection, "primary_marketplace")
	marketplace_id = frappe.db.get_value("Amazon Marketplace", marketplace, "marketplace_id") if marketplace else None
	if not marketplace_id:
		raise ValueError(f"{settings.store_connection} has no primary marketplace")

	shared = ([not_listable] if not_listable else []) + list(reply.get("needs_review") or []) + list(reply.get("notes") or []) + problems + photo_notes
	common = {
		"product_type": product_type,
		"brand": settings.listing_brand,
		"description": reply.get("description") or "",
		"fulfillment_channel": gates.fulfillment_channel,
	}

	def write(sku, values, notes, pictures, options):
		if not frappe.db.exists("Amazon Product Listing", sku):
			listings.draft_listing(sku, connection=settings.store_connection, ignore_permissions=True)
		listing = frappe.get_doc("Amazon Product Listing", sku, for_update=True)
		if listing.asin or listing.listing_status != "incomplete":
			raise ValueError(f"{sku} is already on Amazon; it was not drafted again")
		listing.update(values)
		extra = frappe.parse_json(listing.extra_attributes or "{}")
		extra["country_of_origin"] = [{"value": settings.listing_country_of_origin, "marketplace_id": marketplace_id}]
		if reply.get("hazardous") == "no":
			extra["supplier_declared_dg_hz_regulation"] = NOT_APPLICABLE
		elif extra.get("supplier_declared_dg_hz_regulation") == NOT_APPLICABLE:
			del extra["supplier_declared_dg_hz_regulation"]
		for attribute, value in options.items():
			extra[attribute] = [{"value": value, "marketplace_id": marketplace_id}]
		listing.extra_attributes = frappe.as_json(extra)
		listing.review_notes = "\n".join(notes)
		listing.not_listable = 1 if not_listable else 0
		listing.set("bullet_points", [{"bullet": b} for b in reply.get("bullets") or [] if b])
		listing.set("keywords", [{"keyword": k} for k in keyword_rows(reply.get("keywords") if isinstance(reply.get("keywords"), str) else "")])
		listing.set("images", [
			{"image_url": image["url"], "original_url": image["original_url"], "is_main": image.get("is_main", 0)}
			for image in pictures
		])
		listing.save(ignore_permissions=True)
		return listing

	parent, theme = None, None
	if len(rows) > 1:
		theme = variation_theme(rows)
		parent = parent_sku(candidate)
		values = {**common, "title": titles.get(rows[0].variant_id) or "", "price": None, "quantity": 0, "is_variation_parent": 1, "variation_theme": theme}
		write(parent, values, shared + [type_note], gallery, {})

	skus, log = [], {}
	for row in rows:
		notes = list(shared)
		if row.variant_id not in mains:
			notes.append(f"Variant {row.variant_id} has no main photo")
		notes.append(type_note)
		values = {
			**common,
			"title": titles.get(row.variant_id) or "",
			"price": row.asp,
			"quantity": row.listed_qty or 0,
			"product": row.item,
			"parent_listing": parent,
			"variation_theme": theme,
		}
		main = [{**mains[row.variant_id], "is_main": 1}] if row.variant_id in mains else []
		listing = write(row.item, values, notes, main + gallery, child_attributes(theme, frappe.parse_json(row.options or "{}")) if parent else {})
		skus.append(listing.name)
		log[listing.name] = {"model": settings.listing_model, "photos_kept": [image.image_url for image in listing.images], "photos_dropped": photo_notes, "error": None}
	return skus, log
