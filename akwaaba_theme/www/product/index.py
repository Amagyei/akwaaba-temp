"""/product/<slug> — Akwaaba's bespoke product detail page.

Replaces webshop's stock item generator (which now 301s here via the
`Website Item` override). Product data is derived exactly the way `/shop`
does it — direct SQL against Website Item + Item Price (Akwaaba Retail) +
Size variants — so pricing, the cookie cart, and variant chips stay
consistent across the whole storefront.

Route rule (hooks.py):
    {"from_route": "/product/<path:slug>", "to_route": "product"}
"""

import frappe

from akwaaba_theme.context import with_shared_context
from akwaaba_theme.stock import sold_out_codes

DEFAULT_PRICE_LIST = "Akwaaba Retail"
_SIZE_ORDER = ["XS", "S", "M", "L", "XL", "XXL", "XXXL"]
_SHAPE_TEXT = {
	"Rectangle": "Rectangle, no sleeves",
	"Rectangle with sleeves": "Rectangle, with sleeves added",
	"Shaped dress": "Tailored, with sleeves",
}
_WAIST_NOTE = {"Narrow": "opens up", "Wide": "same width top to bottom"}
_SLIT_TEXT = {"Side": "On the side", "Front": "At the front"}
_BELT_TEXT = {"Inside": "Inside, not visible", "Outside": "On the outside"}


def get_context(context):
	context.no_cache = 1
	context.show_sidebar = False
	context.body_class = "product-page akw-pdp-page"

	slug = (frappe.form_dict.get("slug") or "").strip().strip("/")
	item = _resolve_item(slug)
	if not item:
		# Unknown / unpublished product → fall back to the themed listing.
		frappe.local.flags.redirect_location = "/shop"
		raise frappe.Redirect

	with_shared_context(context)

	# variant_options may adjust item["price"] to the "from" min price, so
	# compute it before reading the price out.
	context.variant_options = _variants(item)

	context.item = item
	context.gallery = _gallery(item)
	context.attachments = _attachments(item, exclude=context.gallery)
	context.specs = _garment_specs(item, context.variant_options) + _specs(item.get("name"))
	context.description = _description(item)
	context.currency = "GHS"
	context.price = item.get("price")
	context.price_from = bool(item.get("price_from"))
	context.sold_out = _sold_out(item, context.variant_options)
	context.in_stock = not (item.get("on_backorder") or context.sold_out)
	context.preselect_size = item.get("preselect_size")
	context.crumbs = _crumbs(item)

	title = item.get("web_item_name") or item.get("item_name") or item.get("item_code")
	context.product_title = title
	context.title = f"{title} — Serwa Kollections"
	context.meta_description = (item.get("short_description") or title)
	return context


# ---------------------------------------------------------------------------
# Data derivation (mirrors www/shop/index.py so pricing/variants stay in sync)
# ---------------------------------------------------------------------------

def _resolve_item(slug):
	"""Look up a published Website Item by web route, then by item code.
	If a *variant* URL is hit, resolve to its template (and remember the
	size so the PDP can preselect it)."""
	if not slug:
		return None

	row = _fetch_one("wi.route = %(slug)s", {"slug": slug}) \
		or _fetch_one("wi.item_code = %(slug)s", {"slug": slug})
	if not row:
		return None

	if row.get("variant_of"):
		tpl = _fetch_one("wi.item_code = %(code)s", {"code": row["variant_of"]})
		if tpl:
			tpl["preselect_size"] = row.get("_size")
			return tpl
	return row


def _fetch_one(where, values):
	values = dict(values, pl=DEFAULT_PRICE_LIST)
	rows = frappe.db.sql(
		f"""
		SELECT
			wi.name, wi.item_code, wi.item_name, wi.web_item_name,
			wi.item_group, wi.route, wi.slideshow, wi.short_description,
			wi.web_long_description, wi.description, wi.has_variants,
			wi.variant_of, wi.on_backorder,
			wi.garment_shape, wi.garment_length, wi.garment_length_inches, wi.garment_waist,
			wi.garment_waist_inches, wi.garment_belt, wi.garment_waist_closed_inches,
			wi.garment_slit, wi.garment_details_hidden,
			COALESCE(NULLIF(wi.website_image, ''), i.image) AS website_image,
			ip.price_list_rate AS price,
			iva.attribute_value AS _size
		FROM `tabWebsite Item` wi
		LEFT JOIN `tabItem` i ON i.item_code = wi.item_code
		LEFT JOIN `tabItem Price` ip
			ON ip.item_code = wi.item_code
			AND ip.price_list = %(pl)s
			AND ip.selling = 1
		LEFT JOIN `tabItem Variant Attribute` iva
			ON iva.parent = wi.item_code AND iva.attribute = 'Size'
		WHERE wi.published = 1 AND {where}
		LIMIT 1
		""",
		values,
		as_dict=True,
	)
	return rows[0] if rows else None


def _variants(item):
	"""Size or colour variants for a template item, ordered XS→XXXL. Sets the parent's
	'from' price to the min in-stock variant price (matches the card)."""
	if not item.get("has_variants"):
		return []

	variants = frappe.db.sql(
		"""
		SELECT
			wi.item_code, wi.on_backorder, wi.website_image, wi.slideshow, wi.garment_length_inches,
			iva.attribute, iva.attribute_value AS size,
			ip.price_list_rate AS price
		FROM `tabWebsite Item` wi
		JOIN `tabItem Variant Attribute` iva
			ON iva.parent = wi.item_code AND iva.attribute IN ('Size', 'Colour')
		LEFT JOIN `tabItem Price` ip
			ON ip.item_code = wi.item_code
			AND ip.price_list = %(pl)s
			AND ip.selling = 1
		WHERE wi.variant_of = %(tpl)s AND wi.published = 1
		""",
		{"pl": DEFAULT_PRICE_LIST, "tpl": item["item_code"]},
		as_dict=True,
	)

	def _size_key(v):
		try:
			return _SIZE_ORDER.index(v.size)
		except ValueError:
			return 999

	variants.sort(key=_size_key)
	sold_out = sold_out_codes([v.item_code for v in variants])
	opts = [
		{
			"code": v.item_code,
			"size": v.size,
			"price": float(v.price or 0),
			"oos": bool(v.on_backorder) or v.item_code in sold_out,
			"images": _gallery(v),
			"length_inches": v.garment_length_inches,
		}
		for v in variants
	]
	item["option_word"] = "colour" if any(v.attribute == "Colour" for v in variants) else "size"

	in_stock = [o["price"] for o in opts if not o["oos"] and o["price"]]
	if in_stock:
		item["price"] = min(in_stock)
		item["price_from"] = True
	return opts


def _gallery(item):
	"""Hero image + any Website Slideshow images, de-duplicated."""
	imgs = []
	hero = item.get("website_image")
	if hero:
		imgs.append(hero)
	if item.get("slideshow"):
		rows = frappe.db.sql(
			"""
			SELECT image FROM `tabWebsite Slideshow Item`
			WHERE parent = %s AND parenttype = 'Website Slideshow'
			  AND IFNULL(image, '') != ''
			ORDER BY idx
			""",
			item["slideshow"],
			as_dict=True,
		)
		for r in rows:
			if r.image and r.image not in imgs:
				imgs.append(r.image)
	return imgs


def _sold_out(item, variant_options):
	if item.get("has_variants") and variant_options:
		return all(o["oos"] for o in variant_options)
	return item.get("item_code") in sold_out_codes([item.get("item_code")])


def _description(item):
	"""The long text, unless it only repeats what the page already shows."""
	text = item.get("web_long_description") or item.get("description") or ""
	plain = frappe.utils.strip_html(text).strip()
	shown = {(item.get("short_description") or "").strip(), (item.get("item_name") or "").strip()}
	return "" if plain in shown else text


def _attachments(item, exclude=()):
	"""Public file attachments on the item's Item + Website Item documents.

	Distinct from _gallery(): that's the curated hero/slideshow; this is
	whatever files the admin attached to the document directly, shown as a
	simple "Gallery" strip further down the page. Photos already in the top
	gallery are skipped (setting Item.image auto-attaches the hero file).
	"""
	targets = [("Item", item.get("item_code"))]
	if item.get("name"):
		targets.append(("Website Item", item["name"]))

	seen = set(exclude or ())
	files = []
	for doctype, name in targets:
		if not name:
			continue
		rows = frappe.get_all(
			"File",
			filters={"attached_to_doctype": doctype, "attached_to_name": name, "is_private": 0},
			fields=["file_url", "file_name"],
			order_by="creation asc",
		)
		for row in rows:
			if row.file_url and row.file_url not in seen:
				seen.add(row.file_url)
				files.append(row)
	return files


def _garment_specs(item, variant_options):
	"""Fit details for the buyer, from the same fields the image model is told. "No belt" and
	"No slit" are for the model: they'd only be noise here. Each option's own length wins."""
	belt = _BELT_TEXT.get(item.get("garment_belt"))
	closes = item.get("garment_waist_closed_inches")
	if item.get("garment_details_hidden"):
		return []

	lengths = [f"{v['size']}: {v['length_inches']} in" for v in variant_options if v.get("length_inches")]
	length = " · ".join(lengths) or _joined(item.get("garment_length"), _inches(item.get("garment_length_inches")))
	waist = _joined(item.get("garment_waist"), _inches(item.get("garment_waist_inches")), _WAIST_NOTE.get(item.get("garment_waist")))
	rows = [
		("Shape", _SHAPE_TEXT.get(item.get("garment_shape"))),
		("Length", length),
		("Waist", waist),
		("Belt", belt and _joined(belt, f"closes the waist to {closes} in" if closes else "adjusts the waist")),
		("Slit", _SLIT_TEXT.get(item.get("garment_slit"))),
	]
	return [{"label": label, "description": text} for label, text in rows if text]


def _inches(value):
	return f"{value} in" if value else None


def _joined(*parts):
	return ", ".join(filter(None, parts))


def _specs(wi_name):
	if not wi_name:
		return []
	return frappe.db.sql(
		"""
		SELECT label, description FROM `tabItem Website Specification`
		WHERE parent = %s AND parenttype = 'Website Item'
		ORDER BY idx
		""",
		wi_name,
		as_dict=True,
	)


def _crumbs(item):
	"""Breadcrumb that only ever points at themed routes."""
	crumbs = [
		{"label": "Home", "route": "/"},
		{"label": "Shop", "route": "/shop"},
	]
	group = item.get("item_group")
	if group:
		group_route = frappe.db.get_value("Item Group", group, "route") or group
		crumbs.append({"label": group, "route": "/shop?category=" + group_route})
	crumbs.append({
		"label": item.get("web_item_name") or item.get("item_name") or item.get("item_code"),
		"route": None,
	})
	return crumbs
