"""Same photos, second method: redraw each run with the garment kept, and label every run
by how it was made, so the two sit side by side in review.

	Reference · redrawn     the model redraws the whole photo, garment included (how
	                        everything was made so far)
	Canvas · garment kept   the garment's own pixels stay; the model draws only the
	                        person and the scene around it (image Mac, "canvas": "auto")

Nothing here goes live. Canvas drafts land in each item's Studio session like any other
run; pick the keepers and finalize as usual (for a session that was already completed,
"add to existing item" puts them on the same item).

	bench --site akwaaba.site execute akwaaba_theme.studio.canvas.requeue_all --kwargs "{'dry_run': True}"
	bench --site akwaaba.site execute akwaaba_theme.studio.canvas.requeue_all
	bench --site akwaaba.site execute akwaaba_theme.studio.canvas.requeue_all --kwargs "{'include_completed': True}"
	bench --site akwaaba.site execute akwaaba_theme.studio.canvas.requeue --kwargs "{'session': 'STU-0001', 'hem': 0.83}"
"""

import json
import random

import frappe
from frappe.utils import cint, now_datetime

from akwaaba_theme.studio import api, gemini, local_engine

CANVAS = "Canvas · garment kept"
REFERENCE = "Reference · redrawn"
METHODS = (CANVAS, REFERENCE)
SEP = " · "


def method_of(label):
	label = label or ""
	return next((m for m in METHODS if label == m or label.startswith(m + SEP)), None)


def base_label(label):
	"""The model · arc part of a label, without the method."""
	m = method_of(label)
	rest = (label or "")[len(m):].lstrip(" ·") if m else (label or "")
	return rest or None


def with_method(method, label):
	base = base_label(label)
	return f"{method}{SEP}{base}" if base else method


def label_reference_runs(sess):
	"""Everything drawn before canvas mode was a reference redraw: say so, on the rows already
	here and on drafts still waiting on the image Mac (they land with the label they're sent with)."""
	changed = False
	for r in sess.images:
		if r.kind in api.GALLERY_KINDS and not method_of(r.run_label):
			r.run_label = with_method(REFERENCE, r.run_label)
			changed = True
	waiting = api._host_jobs(sess)
	for j in waiting:
		if not method_of(j.get("label")):
			j["label"] = with_method(REFERENCE, j.get("label"))
			changed = True
	if changed:
		sess.host_jobs = json.dumps(waiting) if waiting else None
	return changed


def runs_to_redo(sess):
	"""[(prompt, model · arc label or None, option label or None)] drawn by reference and not yet by canvas."""
	done, todo = set(), []
	sources = [(r.prompt, r.run_label, r.option_label) for r in sess.images if r.kind in api.GALLERY_KINDS and r.prompt]
	sources += [(j.get("prompt"), j.get("label"), j.get("option_label")) for j in api._host_jobs(sess)]
	for prompt, label, option in sources:
		combo = (prompt, base_label(label), option or None)
		if method_of(label) == CANVAS:
			done.add(combo)
	for prompt, label, option in sources:
		combo = (prompt, base_label(label), option or None)
		if method_of(label) != CANVAS and combo not in done and combo not in todo:
			todo.append(combo)
	return todo


@frappe.whitelist(methods=["POST"])
def requeue(session, hem=None, dry_run=False):
	"""Queue a canvas drawing for every run of this session that only has a reference one."""
	api.require_studio_user()
	url = (api._settings().local_engine_url or "").strip()
	if not url:
		frappe.throw("No local image tool is set up in Akwaaba Studio Settings.")
	sess = frappe.get_doc(api.SESSION, session)
	hem = float(hem) if hem not in (None, "") else None
	plan, skipped = [], []
	s = api._settings()

	for prompt_name, base, option in runs_to_redo(sess):
		if not frappe.db.exists(api.PROMPT, prompt_name):
			skipped.append(f"{prompt_name}: the style no longer exists")
			continue
		p = frappe.get_doc(api.PROMPT, prompt_name)
		person = story = None
		if cint(p.uses_model_arc):
			parts = (base or "").split(SEP)
			if len(parts) != 2 or not frappe.db.exists(api.MODEL, parts[0]) or not frappe.db.exists(api.ARC, parts[1]):
				skipped.append(f"{p.title}: couldn't tell which model and arc it used ({base or 'no label'})")
				continue
			person, story = frappe.get_doc(api.MODEL, parts[0]), frappe.get_doc(api.ARC, parts[1])
		_, size = api._model_for(p, s)
		plan.append({
			"prompt": p, "size": size, "option": option, "label": with_method(CANVAS, base),
			"text": api._full_prompt(p, s, person, story, api._garment_details(sess, option)),
		})

	summary = {
		"session": sess.name, "title": sess.title, "status": sess.status, "item": sess.item,
		"queue": [f"{j['prompt'].title}{' [' + j['option'] + ']' if j['option'] else ''} → {j['label']}" for j in plan],
		"skipped": skipped,
	}
	if dry_run or not plan:
		return summary

	label_reference_runs(sess)
	waiting = api._host_jobs(sess)
	sources, errors = {}, []
	for j in plan:
		p, option = j["prompt"], j["option"]
		if option not in sources:
			sources[option] = api._file_bytes(sess, api._source_for(sess, option))
		seed = random.randrange(2**31)
		try:
			job_id = local_engine.submit_job(
				url=url, prompt=j["text"], image_bytes=sources[option],
				aspect_ratio=p.aspect_ratio or "3:4", image_size=j["size"], seed=seed,
				canvas="auto", hem=hem,
			)
		except gemini.GeminiError as e:
			errors.append(f"{p.title}: {e}")
			continue
		waiting.append({
			"job_id": job_id, "key": api._job_key("canvas\n" + j["text"], option), "seed": seed,
			"prompt": p.name, "label": j["label"], "option_label": option, "sent": str(now_datetime()),
			"method": "canvas",
		})

	sess.host_jobs = json.dumps(waiting) if waiting else None
	if len(waiting):
		sess.status = "Generating"  # also reopens a completed session for review
		sess.generating_since = now_datetime()
	if errors:
		sess.last_error = "\n".join(errors)
	sess.save(ignore_permissions=True)
	frappe.db.commit()
	summary["errors"] = errors
	summary["queued"] = len(plan) - len(errors)
	return summary


def requeue_all(dry_run=False, include_completed=False, hem=None):
	"""Every session with reference runs gets canvas runs of the same styles on the same photo."""
	url = (api._settings().local_engine_url or "").strip()
	if not url:
		frappe.throw("No local image tool is set up in Akwaaba Studio Settings.")
	if not dry_run and "canvas" not in local_engine.features(url=url):
		frappe.throw("The image Mac doesn't offer canvas mode yet: update it to the canvas-test branch and restart it.")

	frappe.set_user("Administrator")
	# Drafts already finished on the image Mac come home first, labelled as reference runs.
	if not dry_run:
		for name in frappe.get_all(api.SESSION, filters={"host_jobs": ["is", "set"]}, pluck="name"):
			sess = frappe.get_doc(api.SESSION, name)
			if label_reference_runs(sess):
				sess.save(ignore_permissions=True)
		frappe.db.commit()
		api.collect_host_jobs()

	statuses = ["Draft", "Generating", "Review"] + (["Completed"] if include_completed else [])
	results = []
	for name in frappe.get_all(api.SESSION, filters={"status": ["in", statuses]}, pluck="name", order_by="creation asc"):
		r = requeue(name, hem=hem, dry_run=dry_run)
		if r["queue"] or r["skipped"]:
			results.append(r)
	completed = frappe.db.count(api.SESSION, {"status": "Completed"}) if not include_completed else 0

	print(f"{'Would queue' if dry_run else 'Queued'} canvas drawings for {len(results)} session(s):")
	for r in results:
		print(f"\n{r['session']}  {r['title']}  [{r['status']}]{'  item ' + r['item'] if r['item'] else ''}")
		for line in r["queue"]:
			print(f"  + {line}")
		for line in r["skipped"]:
			print(f"  - skipped {line}")
		for line in r.get("errors") or []:
			print(f"  ! {line}")
	if completed:
		print(f"\n{completed} completed session(s) left alone; add include_completed to redo those too.")
	return results
