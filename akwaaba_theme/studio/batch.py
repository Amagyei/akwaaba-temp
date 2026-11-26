"""Load folders of garment photos into Studio and the catalog, from a CSV the owner edits.

One row is one garment. `photos` lists its photos inside `folder` (relative to the CSV),
separated by spaces; the first one leads.

	sessions   every row without a `session` gets a Studio session: the first photo is
	           the Original, the rest are Extras, and the row's length and shape are set
	           so later AI runs are told about them. The session name goes back in the row.
	finalize   every row with a session, a `name`, a `group` and a `price` is saved to the
	           catalog as a new Item and Website Item, under `code` when given (else the
	           group's next code). With `existing_item` set, its photos
	           are added to that item instead (for a garment already in the shop).
	           `photos_from` = originals (the default) uses the garment's own photos;
	           studio uses what's ticked in /studio. Only rows with publish = 1 go on the
	           shop. The item code goes back in the row.

Nothing is written unless --apply is given. From the bench's sites folder:

	../env/bin/python -I -m akwaaba_theme.studio.batch sessions ../catalog/garments.csv --site akwaaba.site
	../env/bin/python -I -m akwaaba_theme.studio.batch finalize ../catalog/garments.csv --site akwaaba.site --apply
"""

import argparse
import csv
import os

import frappe
from frappe.utils import cint, flt

from akwaaba_theme.studio import api, catalog

COLUMNS = (
	"folder", "photos", "group", "name", "code", "price", "length", "shape", "existing_item",
	"photos_from", "publish", "description", "note", "session", "item_code",
)
PHOTOS_FROM = ("originals", "studio")


# ---------------------------------------------------------------------------
# The sheet
# ---------------------------------------------------------------------------

def read_sheet(path):
	with open(path, newline="", encoding="utf-8-sig") as f:
		rows = [{k: (v or "").strip() for k, v in row.items() if k} for row in csv.DictReader(f)]
	for row in rows:
		for col in COLUMNS:
			row.setdefault(col, "")
	return rows


def write_sheet(path, rows):
	"""Write back in place, keeping any columns the owner added."""
	extra = [k for k in (rows[0] if rows else {}) if k not in COLUMNS]
	tmp = f"{path}.tmp"
	with open(tmp, "w", newline="", encoding="utf-8") as f:
		w = csv.DictWriter(f, fieldnames=list(COLUMNS) + extra)
		w.writeheader()
		w.writerows(rows)
	os.replace(tmp, path)


def photo_paths(row, base):
	names = row["photos"].split()
	if not names:
		raise ValueError("no photos listed")
	paths = [os.path.join(base, row["folder"], n) for n in names]
	missing = [os.path.basename(p) for p in paths if not os.path.isfile(p)]
	if missing:
		raise ValueError(f"not in {row['folder']}: {', '.join(missing)}")
	return paths


def garment(row):
	g = {}
	if row["length"]:
		g["garment_length"] = row["length"]
	if row["shape"]:
		g["garment_shape"] = row["shape"]
	return g


def problems(row, base, for_finalize=False):
	"""What stops this row, as a list of short reasons (empty when it's fine)."""
	out = []
	try:
		photo_paths(row, base)
	except ValueError as e:
		out.append(str(e))
	for field, value in garment(row).items():
		if value not in api.GARMENT_CHOICES[field]:
			out.append(f"{field.replace('garment_', '')} must be one of {', '.join(api.GARMENT_CHOICES[field])}")
	if (row["photos_from"] or "originals") not in PHOTOS_FROM:
		out.append("photos_from must be originals or studio")
	if row["price"]:
		try:
			float(row["price"])
		except ValueError:
			out.append(f"price {row['price']!r} isn't a number")
	if for_finalize and not row["existing_item"]:
		if not row["group"]:
			out.append("no group")
		if not row["name"]:
			out.append("no name yet")
		if not flt(row["price"]):
			out.append("no price yet")
	return out


def _duplicate_photos(rows):
	seen, dupes = {}, []
	for i, row in enumerate(rows):
		for n in row["photos"].split():
			key = (row["folder"], n.lower())
			if key in seen:
				dupes.append(f"{row['folder']}/{n} is on rows {seen[key] + 2} and {i + 2}")
			seen[key] = i
	return dupes


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------

def make_session(row, base):
	"""A Studio session holding this garment's photos, as if taken on the phone."""
	paths = photo_paths(row, base)
	lead = row["name"] or os.path.splitext(os.path.basename(paths[0]))[0]
	sess = frappe.get_doc({
		"doctype": api.SESSION,
		"title": " - ".join(filter(None, [row["group"], lead])),
		"status": "Draft",
	}).insert(ignore_permissions=True)
	f = api._save_file(sess, api._normalise(_read(paths[0])), "source", field="source_image")
	sess.source_image = f.file_url
	sess.append("images", {"image": f.file_url, "kind": "Original", "include": 1})
	for n, path in enumerate(paths[1:], 1):
		f = api._save_file(sess, api._normalise(_read(path)), f"extra-{n}")
		sess.append("images", {"image": f.file_url, "kind": "Extra", "include": 1})
	sess.save(ignore_permissions=True)
	api._set_garment_details(sess, garment(row))
	return sess


def finalize_row(row):
	"""Save the row's session to the catalog through Studio's own finalize."""
	sess = frappe.get_doc(api.SESSION, row["session"])
	if sess.status == "Completed":
		return {"item_code": sess.item, "already": True}

	use_studio = row["photos_from"] == "studio"
	selection, main = {}, None
	for r in sess.images:
		if r.kind in api.GALLERY_KINDS:
			selection[r.name] = cint(r.include) if use_studio else 0
		else:
			selection[r.name] = cint(r.include) if use_studio else 1
		if use_studio and cint(r.is_main):
			main = r.name
		elif not use_studio and r.kind == "Original":
			main = r.name
	data = {"selection": selection, "main": main, "garment": garment(row)}

	if row["existing_item"]:
		data.update(mode="existing", existing_item=row["existing_item"], set_main=0)
	else:
		ensure_group(row["group"])
		data.update(
			mode="new",
			item_code=row["code"],
			item_name=row["name"],
			item_group=row["group"],
			price=flt(row["price"]),
			description=row["description"],
			publish=cint(row["publish"]),
		)
	return api.finalize(sess.name, frappe.as_json(data))


def ensure_group(name):
	if frappe.db.exists("Item Group", name):
		return
	root = frappe.db.get_value("Item Group", {"is_group": 1, "parent_item_group": ["in", ["", None]]}) or "All Item Groups"
	frappe.get_doc({
		"doctype": "Item Group",
		"item_group_name": name,
		"parent_item_group": root,
		"is_group": 0,
		"show_in_website": 1,
	}).insert(ignore_permissions=True)


def run(step, sheet, apply=False, log=print):
	"""Run one step over the sheet. Returns {"done": n, "skipped": [(row_no, reason)]}."""
	base = os.path.dirname(os.path.abspath(sheet))
	rows = read_sheet(sheet)
	dupes = _duplicate_photos(rows)
	if dupes:
		raise ValueError("A photo is listed twice: " + "; ".join(dupes))

	done, skipped = 0, []
	try:
		for i, row in enumerate(rows):
			no = i + 2  # the sheet's own row number, header being row 1
			label = row["name"] or f"{row['folder']}/{row['photos'].split()[0] if row['photos'] else '?'}"

			if step == "sessions":
				if row["session"]:
					continue
				why = problems(row, base)
			else:
				if row["item_code"] or not row["session"]:
					continue
				why = problems(row, base, for_finalize=True)
				if not why and not frappe.db.exists(api.SESSION, row["session"]):
					why = [f"session {row['session']} doesn't exist"]
			if why:
				skipped.append((no, f"{label}: {'; '.join(why)}"))
				continue

			if not apply:
				if step == "sessions":
					log(f"row {no}: would start a session for {label} ({len(row['photos'].split())} photo(s))")
				else:
					if row["existing_item"]:
						log(f"row {no}: would add the photos of {label} to {row['existing_item']}")
					else:
						target = row["code"] or catalog.suggest_item_code(row["group"], row["name"])
						log(f"row {no}: would save {label} as {target}" + (" and publish" if cint(row["publish"]) else ""))
				done += 1
				continue

			try:
				if step == "sessions":
					sess = make_session(row, base)
					row["session"] = sess.name
					log(f"row {no}: {label} → {sess.name}")
				else:
					out = finalize_row(row)
					row["item_code"] = out["item_code"]
					log(f"row {no}: {label} → {out['item_code']}" + (" (already saved)" if out.get("already") else ""))
				frappe.db.commit()
				done += 1
			except Exception as e:
				frappe.db.rollback()
				skipped.append((no, f"{label}: {e}"))
	finally:
		if apply:
			write_sheet(sheet, rows)

	for no, why in skipped:
		log(f"row {no} skipped: {why}")
	log(f"{'Done' if apply else 'Dry run'}: {done} row(s) {'' if apply else 'ready '}for {step}, {len(skipped)} skipped.")
	return {"done": done, "skipped": skipped}


def _read(path):
	with open(path, "rb") as f:
		return f.read()


def main(argv=None):
	p = argparse.ArgumentParser(prog="akwaaba_theme.studio.batch", description=__doc__.split("\n")[0])
	p.add_argument("step", choices=("sessions", "finalize"))
	p.add_argument("sheet", help="the garments CSV")
	p.add_argument("--site", required=True)
	p.add_argument("--apply", action="store_true", help="write; without it nothing changes")
	a = p.parse_args(argv)

	sheet = os.path.abspath(a.sheet)
	frappe.init(site=a.site, sites_path=".")
	frappe.connect()
	try:
		frappe.set_user("Administrator")
		frappe.flags.mute_emails = True
		run(a.step, sheet, apply=a.apply)
	finally:
		frappe.destroy()


if __name__ == "__main__":
	main()
