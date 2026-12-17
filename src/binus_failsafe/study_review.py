"""Explicit owner-reviewed completion through observed BINUS modal controls."""
from itertools import groupby
import re

from playwright.sync_api import Error as BrowserError

from . import study_session as study
from .discovery import DiscoveryError, require, verified_page
from .material_sync import study_progress
from .study_batch import display, reason
from .study_jobs import key

MODAL_TEXT = re.compile(
    r"By (?:clicking this button|selecting this option), you acknowledge that you have completed reviewing the material\.",
    re.I,
)
CATEGORIES = {"Lecture Notes", "Supporting Material"}


class ReviewRender:
    def check(self):
        pass


def confirm(scope):
    modal = scope.locator(".sweet-alert:visible").filter(has_text=MODAL_TEXT)
    try:
        modal.wait_for(state="visible",timeout=5000)
    except BrowserError as exc:
        raise DiscoveryError("Expected BINUS reviewed-material confirmation did not appear.") from exc
    require(modal.count()==1 and modal.get_by_text("Confirmation",exact=True).count()==1,
            "BINUS showed an ambiguous confirmation.")
    ok = modal.get_by_role("button",name=re.compile(r"^ok$",re.I))
    require(ok.count()==1 and ok.is_enabled(),"BINUS confirmation has no enabled OK button.")
    ok.click(timeout=5000)
    try:
        modal.wait_for(state="hidden",timeout=12000)
    except BrowserError as exc:
        raise DiscoveryError("BINUS confirmation stayed open after OK. Check its status before trying again.") from exc


def mark(page,item,rows,row):
    require(row.get("isAssessment") is False and study_progress(row) in ("Not started","In progress"),
            "BINUS did not verify an eligible unfinished learning resource.")
    require(sum(r.get("name")==item["title"] and r.get("tabName")==item["kind"] for r in rows)==1,
            "The classroom title is ambiguous.")
    if item["kind"]=="Lecture Notes":
        from .study_batch import document_format
        format,issue = document_format(row,item)
        require(format==".pdf",issue or "No verified PDF viewer for this lecture note.")
        viewer = study.launch_item(page,item,rows)
        require(bool(viewer),"The lecture note's BINUS viewer is unavailable.")
        display(page,viewer,item,ReviewRender(),0,format=".pdf")
        if viewer is page:
            target = page.locator('.cd-material-container iframe[title="Article Viewer"]')
            scope = target.element_handle(timeout=3000).content_frame()
        else:
            scope = viewer
        require(scope is not None and study.viewer_matches(scope.url,item),"Lecture-note viewer identity changed.")
        control = scope.get_by_role("button",name=re.compile(r"^mark resource as complete$",re.I))
        if not control.count():
            return "No completion button in this viewer. Checked for native completion after rendering."
    else:
        require(item["kind"]=="Supporting Material" and row.get("resourceType") in ("Pdf","Document","Link"),
                "The selected supporting activity has no verified completion workflow.")
        card = study.material_card(page,item)
        table_row = card.locator("tr").filter(has=page.get_by_text(item["title"],exact=True))
        label = table_row.get_by_text("Mark as complete",exact=True)
        require(table_row.count()==1 and label.count()==1,"No verified completion control for this supporting row.")
        scope = page
        control = label.locator(":scope > div")
        require(control.count()==1 and control.evaluate("e => getComputedStyle(e).cursor==='pointer'",timeout=3000),
                "The supporting row's completion control is disabled or ambiguous.")
    require(control.count()==1 and control.is_visible(),"BINUS completion control is missing or ambiguous.")
    control.evaluate("e=>e.scrollIntoView({block:'center'})",timeout=3000)
    control.click(timeout=7000)
    confirm(scope)
    return ""


def run(db,directory,settings,selections):
    requested = set(selections)
    items = [r for r in study.queue(db,include_completed=True,active_only=True)
             if "/".join(key(r)) in requested and r["kind"] in CATEGORIES]
    require(items and len(items)==len(requested),"Every selection must match a current lecture note or supporting material.")
    failures = 0
    with verified_page(directory,settings,visible=True) as page:
        for _,group in groupby(items,key=lambda r:key(r)[:2]):
            items = list(group)
            try:
                rows = study.classroom(page,items[0],db)
            except (BrowserError,DiscoveryError,ValueError) as exc:
                for i in items:
                    print(f"{i['title']}: Classroom read failed — {reason(exc)}")
                failures += len(items)
                continue
            attempted = []
            for item in items:
                row = study.match_item(rows,item)
                if row and study_progress(row)=="Completed":
                    study.save_result(db,item,"Completed")
                    print(f"{item['title']}: Already confirmed complete")
                    continue
                problem = ""
                before = set(page.context.pages)
                try:
                    require(row is not None,"Material identity or eligibility changed.")
                    problem = mark(page,item,rows,row)
                except (BrowserError,DiscoveryError,ValueError) as exc:
                    problem = reason(exc)
                finally:
                    for child in page.context.pages:
                        if child not in before and not child.is_closed():
                            try:
                                child.close()
                            except BrowserError:
                                pass
                attempted.append((item,problem))
                if problem and page.locator(".sweet-alert:visible").count():
                    rows,failed = verify(db,page,attempted)
                    failures += failed
                    attempted.clear()
            if attempted:
                _,failed = verify(db,page,attempted)
                failures += failed
    return int(bool(failures))


def verify(db,page,attempts):
    rows,issue = [],""
    try:
        rows = study.classroom(page,attempts[0][0],db)
    except (BrowserError,DiscoveryError,ValueError) as exc:
        issue = reason(exc)
    incomplete = 0
    for item,problem in attempts:
        status = study.progress_of(rows,item)
        if status!="Unverified":
            study.save_result(db,item,status)
        incomplete += status!="Completed"
        print(f"{item['title']}: {status}" + (f" — {problem or issue or 'BINUS has not confirmed completion.'}"
              if status!="Completed" else ""))
    return rows,incomplete
