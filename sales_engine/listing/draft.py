import frappe
from alaiy_os_commerce import channels
from alaiy_os_commerce.alaiy_os_commerce.doctype.item_shortlist.item_shortlist import update_listing_status
from alaiy_os_commerce.supplier_item import get_item_images
from alaiy_os_connector_amazon_sp_api import connections
from alaiy_os_connector_amazon_sp_api.spapi import listings, product_types
from frappe.utils import now_datetime

from sales_engine.listing import copy, images, progress
from sales_engine.proposals import create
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
	"pattern": "PATTERN",
	"pattern type": "PATTERN",
	"print": "PATTERN",
	"material": "MATERIAL",
	"number of items": "NUMBER_OF_ITEMS",
	"pack quantity": "NUMBER_OF_ITEMS",
	"package quantity": "NUMBER_OF_ITEMS",
}


PARTS = {"SIZE_COLOR": {"COLOR", "SIZE"}}
MIN_PHOTOS = 6


class NeedsBrand(ValueError):
	pass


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


def theme_part(option):
	"""A part of an Amazon variation theme as the attribute it names: COLOR_NAME is COLOR."""
	return option.upper().removesuffix("_NAME")


def amazon_theme(theme, product_type, schema):
	"""The product type's own name for the theme, or None when it has none that is not retired.
	Amazon names some themes after the attribute's _NAME form (STYLE_NAME, SIZE_NAME/COLOR_NAME);
	those count as the same theme."""
	name = (((schema or {}).get("properties") or {}).get("variation_theme") or {}).get("items", {}).get("properties", {}).get("name") or {}
	retired = set((name.get("$lifecycle") or {}).get("enumDeprecated") or [])
	wanted = PARTS.get(theme, {theme})
	live = [option for option in name.get("enum") or [] if option not in retired]
	# The exact name first, then the _NAME form.
	for option in live:
		if set(option.split("/")) == wanted:
			return option
	for option in live:
		if {theme_part(part) for part in option.split("/")} == wanted:
			return option
	return None


def no_theme_note(theme, product_type):
	wanted = " and ".join(sorted(PARTS.get(theme, {theme}))).lower().replace("_", " ")
	return (
		f"Listed as separate products: Amazon product type {product_type} has no variation theme for {wanted}, "
		"so each variant is its own listing"
	)


def child_attributes(theme, options, family_theme=None):
	"""Each child's values in the attribute its family's theme names: color, size, style...
	A theme Amazon names in the _NAME form (STYLE_NAME) still takes the plain attribute."""
	single = theme_part(family_theme).lower() if family_theme and "/" not in family_theme else None
	values = {}
	for name, value in options.items():
		attribute = theme_of(name) if theme == "SIZE_COLOR" else (single or theme)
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


def queue(candidate, feedback=None):
	if not frappe.db.get_single_value("Sales Engine Settings", "server_drafting"):
		frappe.db.set_value("Sourcing Candidate", candidate, {"listing_status": "Waiting for Claude", "listing_feedback": frappe.as_json(feedback) if feedback else None})
		return
	frappe.db.set_value("Sourcing Candidate", candidate, "listing_status", "Drafting")
	progress.queued(candidate)
	frappe.enqueue(
		"sales_engine.listing.draft.run",
		queue="long",
		candidate=candidate,
		feedback=feedback,
		job_id=f"listing-draft-{candidate}",
		deduplicate=True,
		enqueue_after_commit=True,
	)


def run(candidate, feedback=None):
	frappe.db.savepoint("listing_draft")
	log = {}
	# Live in the cache as it goes; kept on the candidate below, after any rollback.
	tracker = progress.Tracker(candidate)
	try:
		doc = frappe.get_doc("Sourcing Candidate", candidate)
		skus, log = draft(doc, feedback, tracker=tracker)
		tracker.step("approval")
		ask_approvals(doc, skus)
		values = {"listing_status": "Drafted", "listing_error": None}
		state = "done"
	except NeedsBrand as e:
		frappe.db.rollback(save_point="listing_draft")
		values = {"listing_status": "Needs brand", "listing_error": str(e)}
		state = "needs_brand"
	except Exception:
		frappe.db.rollback(save_point="listing_draft")
		frappe.log_error(f"Listing draft failed for {candidate}", frappe.get_traceback())
		values = {"listing_status": "Failed", "listing_error": frappe.get_traceback().strip().splitlines()[-1]}
		state = "failed"
	frappe.db.set_value("Sourcing Candidate", candidate, values)
	progress.keep(candidate, tracker.finish(state, values["listing_error"]))
	record(candidate, with_feedback({"at": str(now_datetime()), "error": values["listing_error"], "skus": log}, feedback, log))
	customer, items = frappe.db.get_value("Sourcing Candidate", candidate, ["customer", "listing_items"])
	for item in (items or "").split():
		update_listing_status(customer, item)
	frappe.db.commit()


def with_feedback(entry, feedback, log):
	if feedback:
		entry["feedback"] = [comment["id"] for comment in feedback.get("comments") or []]
		entry["replies"] = next((sku_log.get("feedback_replies") for sku_log in log.values() if sku_log.get("feedback_replies")), {})
	return entry


def ask_approvals(candidate, skus):
	parent = frappe.db.get_value("Amazon Product Listing", skus[0], "parent_listing")
	for sku in [parent] if parent else skus:
		ask_approval(candidate, sku)


def ask_approval(candidate, sku):
	if frappe.db.exists("Sales Engine Proposal", {"kind": "publish_listing", "sku": sku, "status": ("in", ["Open", "Failed"])}):
		return
	create.create("publish_listing", candidate.customer, "to_list", {}, f"To list asked for {candidate.name}", sku=sku, sourcing_candidate=candidate.name)


def record(candidate, run_log):
	runs = frappe.parse_json(frappe.db.get_value("Sourcing Candidate", candidate, "listing_runs") or "[]")
	runs.append(run_log)
	frappe.db.set_value("Sourcing Candidate", candidate, "listing_runs", frappe.as_json(runs))


def gather(candidate, load=True, feedback=None, tracker=None):
	tracker = tracker or progress.Silent()
	tracker.step("reading")
	settings = frappe.get_single("Sales Engine Settings")
	required(settings, "listing_model", "listing_max_tokens", "listing_max_images", "image_model", "store_connection", "request_timeout_s", "listing_country_of_origin")
	brands = [{"brand": row.brand, "covers": row.covers} for row in settings.listing_brands]
	if not brands:
		raise NotSet("not set: listing_brands")
	gates = frappe.get_single("Sourcing Gates")
	required(gates, "fulfillment_channel")
	wanted = (candidate.listing_items or "").split()
	rows = [row for row in candidate.variants if row.new_listing and row.passed and (not wanted or row.item in wanted)]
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
	tracker.note(variants=len(rows))
	unloaded = []
	if load:
		tracker.step("photos", total=len(photos), loaded=0, left_out=0)
		for n, p in enumerate(photos, 1):
			if not claude.image_bytes(p["url"], settings.request_timeout_s):
				unloaded.append(p["url"])
			tracker.note(loaded=n - len(unloaded), left_out=len(unloaded))
	photos = [p for p in photos if p["url"] not in unloaded][: settings.listing_max_images]
	if load:
		tracker.note(f"{len(photos)} photo{'' if len(photos) == 1 else 's'} loaded" + (f", {len(unloaded)} left out" if unloaded else ""), used=len(photos))

	first = sources[rows[0].variant_id]
	product = {
		"title": first.title,
		"description": first.description,
		"bullets": (first.bullet_points or "").splitlines(),
		"specs": first.specs,
		"brand": candidate.listing_brand or None,
		"variants": [{"variant_id": row.variant_id, "options": frappe.parse_json(row.options or "{}")} for row in rows],
	}
	if not candidate.listing_brand:
		product["brands"] = brands
	if feedback and feedback.get("comments"):
		product["reviewer_feedback"] = {"current_draft": feedback.get("current") or {}, "comments": feedback["comments"]}
	return {"settings": settings, "gates": gates, "brands": brands, "rows": rows, "photos": photos, "unloaded": unloaded, "product": product, "first": first, "tracker": tracker}


def draft(candidate, feedback=None, tracker=None):
	gathered = gather(candidate, feedback=feedback, tracker=tracker)
	photos = gathered["photos"]
	labels = [label(n, p["variants"]) for n, p in enumerate(photos, 1)]
	reply, problems = copy.write(gathered["product"], list(zip(labels, [p["url"] for p in photos])), tracker=tracker)
	if not reply:
		raise ValueError("listing copy failed: " + "; ".join(problems))
	return write_draft(candidate, gathered, reply, problems)


def save_claude_draft(candidate, reply):
	doc = frappe.get_doc("Sourcing Candidate", candidate)
	if doc.listing_status != "Waiting for Claude":
		frappe.throw(f"{candidate} isn't waiting for a draft (it is {doc.listing_status or 'not approved for listing'}), so this draft wasn't saved over it.")
	reply = frappe.parse_json(reply) if isinstance(reply, str) else dict(reply or {})
	notes = [f"Claude: {reply['verdict']}"] if reply.get("verdict") else []
	notes += [f"Blocker: {text}" for text in reply.get("blockers") or []]
	notes += [f"Question: {text}" for text in reply.get("open_questions") or []]
	feedback = frappe.parse_json(doc.listing_feedback) if doc.listing_feedback else None
	skus, log = write_draft(doc, gather(doc, load=False, feedback=feedback), reply, notes, edit=False)
	ask_approvals(doc, skus)
	frappe.db.set_value("Sourcing Candidate", candidate, {"listing_status": "Drafted", "listing_error": None, "listing_feedback": None})
	record(candidate, with_feedback({"at": str(now_datetime()), "error": None, "skus": log, "by": frappe.session.user}, feedback, log))
	customer, items = frappe.db.get_value("Sourcing Candidate", candidate, ["customer", "listing_items"])
	for item in (items or "").split():
		update_listing_status(customer, item)
	return {"skus": skus, "needs_photos": frappe.db.get_value("Sourcing Candidate", candidate, "needs_photos")}


def write_draft(candidate, gathered, reply, problems, edit=True):
	settings, gates, brands, rows = gathered["settings"], gathered["gates"], gathered["brands"], gathered["rows"]
	photos, unloaded, first = gathered["photos"], gathered["unloaded"], gathered["first"]
	tracker = gathered.get("tracker") or progress.Silent()
	replies = {
		str(row.get("id")): str(row.get("reply") or "").strip()
		for row in reply.get("feedback_replies") or []
		if isinstance(row, dict) and row.get("id") is not None
	}
	brand = candidate.listing_brand or reply.get("brand")
	tracker.step("brand", f"Brand: {brand}" if brand and brand != "none" else None, brand=brand, chosen_by="you" if candidate.listing_brand else "Claude")
	if brand == "none":
		raise NeedsBrand(f"This product fits none of your brands ({', '.join(b['brand'] for b in brands)}). Pick the brand to list it under.")
	if brand not in [b["brand"] for b in brands]:
		raise ValueError("listing copy picked no brand: " + "; ".join(problems))
	frappe.db.set_value("Sourcing Candidate", candidate.name, "listing_brand", brand)

	plan = {p.get("photo"): p for p in reply.get("photos") or [] if isinstance(p, dict)}
	mains, gallery, not_listable = {}, [], None
	# {photo URL: the clean-up the Listing Agent would do}, for photos kept as the supplier's.
	photo_plan = {}
	photo_notes = [f"A photo could not be loaded and was left out: {url}" for url in unloaded]
	editing = edit and settings.listing_edit_photos
	if editing:
		tracker.step("photo_edits", total=len(photos), cleaned=0)
	for n, photo in enumerate(photos, 1):
		if editing:
			tracker.note(f"Cleaning photo {n} of {len(photos)}", cleaned=n - 1)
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
		if asked and (not edit or not settings.listing_edit_photos):
			photo_plan[photo["url"]] = " ".join(asked)
		elif asked:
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

	if not edit:
		usable = len({image["url"] for image in mains.values()} | {image["url"] for image in gallery})
		short = usable < MIN_PHOTOS or any(row.variant_id not in mains for row in rows)
		if short:
			photo_notes.append(f"Needs photos: {usable} of {MIN_PHOTOS} usable.")
		frappe.db.set_value("Sourcing Candidate", candidate.name, "needs_photos", 1 if short else 0)

	if editing:
		dropped = sum(1 for note in photo_notes if " dropped: " in note)
		tracker.note(f"Photos cleaned: {len(photos) - dropped} of {len(photos)} kept", cleaned=len(photos), dropped=dropped)
	type_note = "No product type found"
	similar = next((row.similar_asin for row in rows if row.similar_asin), None)
	tracker.step("product_type", similar_asin=similar)
	titles = reply.get("title_per_variant") or {}
	product_type = None
	schema = None
	try:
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
			if len(rows) > 1 and product_type:
				schema = product_types.get_definition(product_type)
	except NotSet:
		raise
	except Exception as e:
		# The copy and photos are written all the same; the review asks for the product type
		# before the listing can go to Amazon. A family needs it for its variation theme (below).
		frappe.log_error(f"Product type lookup failed for {candidate.name}", frappe.get_traceback())
		product_type, schema = None, None
		type_note = f"No product type: Amazon couldn't be asked ({str(e) or type(e).__name__}). Set it before sending."
	tracker.note(f"Amazon product type: {product_type}" if product_type else "No Amazon product type found", product_type=product_type, note=type_note)

	marketplace = frappe.db.get_value("Amazon Connection", settings.store_connection, "primary_marketplace")
	marketplace_id = frappe.db.get_value("Amazon Marketplace", marketplace, "marketplace_id") if marketplace else None
	if not marketplace_id:
		raise ValueError(f"{settings.store_connection} has no primary marketplace")

	shared = ([not_listable] if not_listable else []) + list(reply.get("needs_review") or []) + list(reply.get("notes") or []) + problems + photo_notes
	common = {
		"product_type": product_type,
		"brand": brand,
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
		listing.flags.updater_reference = {"doctype": "Sourcing Candidate", "docname": candidate.name, "label": "Listing Agent"}
		listing.save(ignore_permissions=True)
		return listing

	tracker.step("writing", f"Writing {len(rows)} listing{'' if len(rows) == 1 else 's'}", listings=len(rows))
	parent, theme, family_theme = None, None, None
	if len(rows) > 1:
		theme = variation_theme(rows)
		family_theme = amazon_theme(theme, product_type, schema) if product_type else None
		if not family_theme:
			# No family Amazon accepts for these variants: each is its own listing, which it does.
			shared = shared + [
				no_theme_note(theme, product_type)
				if product_type
				else "Listed as separate products: without a product type there is no variation theme for a family"
			]
			theme = None
	if family_theme:
		parent = parent_sku(candidate)
		values = {**common, "title": titles.get(rows[0].variant_id) or "", "price": None, "quantity": 0, "is_variation_parent": 1, "variation_theme": family_theme}
		lead = [{**mains[rows[0].variant_id], "is_main": 1}] if rows[0].variant_id in mains else []
		write(parent, values, shared + [type_note], lead + gallery, {})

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
			"variation_theme": family_theme,
		}
		main = [{**mains[row.variant_id], "is_main": 1}] if row.variant_id in mains else []
		listing = write(row.item, values, notes, main + gallery, child_attributes(theme, frappe.parse_json(row.options or "{}"), family_theme) if parent else {})
		skus.append(listing.name)
		log[listing.name] = {"model": settings.listing_model, "photos_kept": [image.image_url for image in listing.images], "photos_dropped": photo_notes, "error": None}
		if photo_plan:
			log[listing.name]["photo_plan"] = {image.image_url: photo_plan[image.image_url] for image in listing.images if image.image_url in photo_plan}
		if replies:
			log[listing.name]["feedback_replies"] = replies
	return skus, log
