"""Classroom helpers shared by the study checks and Process All."""
from datetime import datetime
import re
from urllib.parse import parse_qsl, urlsplit

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout

from .discovery import COURSE, LMS, WIB, cache_check, rendered_session_schedule, require, verified_page
from .material_sync import study_availability, study_kind, study_progress
from .navigation_telemetry import goto
from .settings import secure_host



def queue(db, *, include_completed=False, include_optional=False, include_unavailable=False,
          active_only=False, room=None):
    class_id,session_id = room or (None,None)
    now = datetime.now(WIB).isoformat()
    return db.execute("""WITH clock(now) AS (VALUES(?))
        SELECT r.*,coalesce(a.state,'Unknown') AS availability,
        coalesce(sa.state,'Unknown') AS session_availability,
        coalesce(ss.status,'Unverified') AS session_schedule_status,
        ss.start_at AS session_start_at,ss.end_at AS session_end_at,
        ss.delivery_mode AS session_delivery_mode,
        CASE WHEN coalesce(ss.status,'Unverified')!='Verified' OR ss.start_at IS NULL THEN 'Unknown'
             WHEN ss.start_at>clock.now THEN 'Future'
             WHEN ss.end_at IS NOT NULL AND ss.end_at<clock.now THEN 'Ended'
             ELSE 'Active' END AS session_time_status,
        CASE WHEN ss.status='Verified' AND ss.start_at>clock.now
             AND (coalesce(a.state,'Unknown')!='Available' OR coalesce(sa.state,'Unknown')!='Available')
             THEN 0 ELSE 1 END AS completion_time_eligible,
        v.url,k.course_code,k.component,s.number,c.title AS course_title FROM study_resources r
        JOIN classroom_views v USING(class_id,session_id) JOIN classes k ON k.id=r.class_id
        JOIN courses c ON (c.period_id,c.code)=(k.period_id,k.course_code)
        JOIN sessions s ON (s.class_id,s.id)=(r.class_id,r.session_id)
        LEFT JOIN study_resource_availability a USING(class_id,session_id,resource_id)
        LEFT JOIN session_availability sa ON (sa.class_id,sa.session_id)=(r.class_id,r.session_id)
        LEFT JOIN session_schedule ss ON (ss.class_id,ss.session_id)=(r.class_id,r.session_id)
        JOIN sync_runs b ON b.id=v.run_id CROSS JOIN clock
        WHERE b.id=(SELECT max(id) FROM sync_runs)
        AND k.last_seen=b.observed_at AND s.last_seen=b.observed_at AND (? OR r.progress!='Optional')
        AND (? OR coalesce(a.state,'Unknown')='Available')
        AND (? OR coalesce(sa.state,'Unknown')='Available')
        AND (? OR r.progress!='Completed')
        AND (NOT ? OR coalesce(ss.status,'Unverified')!='Verified' OR ss.start_at IS NULL
             OR ss.start_at<=clock.now
             OR (coalesce(a.state,'Unknown')='Available' AND coalesce(sa.state,'Unknown')='Available'))
        AND (? IS NULL OR (r.class_id,r.session_id)=(?,?))
        ORDER BY k.course_code,k.id,cast(s.number AS INTEGER),s.id,
        CASE r.kind WHEN 'Slide' THEN 0 ELSE 1 END,r.title,r.resource_id""",
                      (now,include_optional,include_unavailable,include_unavailable,include_completed,
                       active_only,class_id,class_id,session_id)).fetchall()


def record_session_schedule(db, class_id, session_id, page):
    parts = urlsplit(page.url)
    if (secure_host(page.url)!=LMS or parts.query or parts.fragment
            or parts.path.rstrip("/")!=f"/lms/course/{class_id}/session/{session_id}"):
        return False
    try:
        page.wait_for_function("""() => {
            const text = document.body ? document.body.innerText : "";
            return /(^|\\n)\\s*Start\\b[:\\s]*\\d{1,2}\\s+\\w{3}\\s+\\d{4}/im.test(text)
                && /(^|\\n)\\s*End\\b[:\\s]*\\d{1,2}\\s+\\w{3}\\s+\\d{4}/im.test(text)
                && /(^|\\n)\\s*Delivery\\s+Mode\\b[:\\s]*\\S/im.test(text);
        }""", timeout=8000)
    except BrowserTimeout:
        pass
    try:
        schedule = rendered_session_schedule(page.locator("body").inner_text())
    except BrowserError:
        schedule = None
    with db:
        if schedule:
            db.execute("""INSERT INTO session_schedule(class_id,session_id,start_raw,start_at,end_raw,end_at,
                delivery_mode,status,observed_at) VALUES(?,?,?,?,?,?,?,'Verified',?)
                ON CONFLICT(class_id,session_id) DO UPDATE SET start_raw=excluded.start_raw,
                start_at=excluded.start_at,end_raw=excluded.end_raw,end_at=excluded.end_at,
                delivery_mode=excluded.delivery_mode,status='Verified',observed_at=excluded.observed_at""",
                (class_id,session_id,schedule["start_raw"],schedule["start_at"],schedule["end_raw"],
                 schedule["end_at"],schedule["delivery_mode"],datetime.now(WIB).isoformat()))
        else:
            db.execute("""INSERT INTO session_schedule(class_id,session_id,status)
                VALUES(?,?,'Unverified') ON CONFLICT(class_id,session_id)
                DO UPDATE SET status='Unverified'""",(class_id,session_id))
    return bool(schedule)


def classroom(page,item,db=None):
    url, sid = item["url"], item["session_id"]
    parts = urlsplit(url)
    require(secure_host(url)==LMS and not parts.query and not parts.fragment
            and parts.path.rstrip("/")==f"/lms/course/{item['class_id']}/session/{sid}",
            "Unexpected classroom address.")
    with page.expect_response(lambda r:listing(r,sid,"Resource/Student")) as main, \
            page.expect_response(lambda r:listing(r,sid,"AdditionalResources")) as extra:
        goto(page,url,"refresh study material catalog",wait_until="domcontentloaded")
    replies = [main.value,extra.value]
    require(page.url.rstrip("/")==url.rstrip("/") and all(r.ok and not r.from_service_worker for r in replies),
            "The live classroom catalog could not be verified.")
    catalog,extras = [r.json() for r in replies]
    cache_check(page)
    require(isinstance(catalog,dict) and catalog.get("courseCode")==item["course_code"]
            and str(catalog.get("sessionNumber"))==str(item["number"]) and catalog.get("ssrComponent")==item["component"]
            and isinstance(catalog.get("resources"),list) and isinstance(extras,list),"Classroom identity changed.")
    rows = catalog["resources"] + extras
    require(all(isinstance(r,dict) and r.get("classSessionId")==sid for r in rows),"Resource session changed.")
    if db is not None:
        record_session_schedule(db,item["class_id"],sid,page)
    return rows


def listing(response,sid,kind):
    return (response.request.method=="GET" and secure_host(response.url)==COURSE and
            urlsplit(response.url).path==f"/func-bm7-course-prod/ClassSession/Session/{sid}/{kind}")


def same_classroom(url,item):
    # Selecting a material chip adds the LMS's materialTab query parameter.
    actual = urlsplit(url)
    return (secure_host(url)==LMS and actual.path.rstrip("/")==urlsplit(item["url"]).path.rstrip("/")
            and not actual.fragment and all(k=="materialTab" for k,_ in parse_qsl(actual.query,keep_blank_values=True)))


def match_item(rows,item):
    matches = [r for r in rows if r.get("id")==item["resource_id"]]
    if len(matches)!=1:
        return None
    row = matches[0]
    if study_kind(row,item["session_id"])==item["kind"] and row.get("name")==item["title"]:
        return row
    return None


def viewer_matches(url,item):
    kind = "video-viewer" if item["kind"]=="Video" else "view-article"
    path = f"/lms/{kind}/{item['class_id']}/{item['session_id']}/{item['resource_id']}"
    return secure_host(url)==LMS and urlsplit(url).path.rstrip("/")==path


def progress_of(rows,item):
    row = match_item(rows,item)
    return study_progress(row) if row else "Unverified"


def launch_item(page,item,rows):
    item = dict(item)
    row = match_item(rows,item)
    if (row is None or not item.get("completion_time_eligible")
            or study_availability(row)!="Available" or study_progress(row) not in ("Not started","In progress")):
        return False
    # BINUS renders one viewer button per card. Identically named resources
    # in the same tab cannot be distinguished using its visible controls.
    if sum(r.get("name")==item["title"] and r.get("tabName")==item["kind"] for r in rows)!=1:
        return False
    return open_card(page,item)


def material_card(page,item):
    tab = page.locator(".bm7-chip__label:visible").filter(has_text=re.compile("^"+re.escape(item["kind"])+"$"))
    selected = page.locator(".bm7-chip.selected").filter(has=tab)
    if not selected.is_visible():
        tab.click()
        selected.wait_for(state="visible")
    heading = page.get_by_text(item["title"],exact=True)
    card = page.locator(".cd-material-container:visible").filter(has=heading)
    title = card.get_by_text(item["title"],exact=True)
    title.wait_for(state="visible")
    require(same_classroom(page.url,item) and card.count()==1
            and title.count()==1,"Ambiguous classroom control.")
    return card


def open_card(page,item):
    card = material_card(page,item)
    heading = page.get_by_text(item["title"],exact=True)
    table = card.locator("tr").filter(has=heading)
    if table.count()==1:
        entry = table.get_by_text(item["title"],exact=True)
        entry.evaluate("e => e.scrollIntoView({block:'center'})")
        with page.expect_popup() as popup:
            entry.click()
        viewer = popup.value
        viewer.wait_for_url(lambda u:viewer_matches(u,item))
        viewer.get_by_text(item["title"],exact=True).first.wait_for(state="visible")
        continue_to_viewer(viewer,item,separate=True)
        return viewer
    continue_to_viewer(card,item,separate=False)
    return page


def continue_to_viewer(scope,item,*,separate):
    if separate:
        target = "video" if item["kind"]=="Video" else 'iframe#fred, iframe[title="a"]'
        button = scope.get_by_role("button",name=re.compile(r"^continue learning$",re.I))
    else:
        title = "Video Viewer" if item["kind"]=="Video" else "Article Viewer"
        target = f'iframe[title="{title}"]'
        button = scope.get_by_role("button",name=re.compile(r"^(start|continue) learning$",re.I))
    viewer = scope.locator(target).filter(visible=True)
    gate = button.filter(visible=True)
    viewer.or_(gate).first.wait_for(state="visible",timeout=15000)
    if not viewer.count():
        require(gate.count()==1,"Ambiguous Continue Learning control.")
        gate.click(timeout=7000)
    viewer.first.wait_for(state="visible",timeout=15000)


def save_result(db,item,status):
    key = (item["class_id"],item["session_id"],item["resource_id"])
    with db:
        db.execute("UPDATE study_resources SET progress=? WHERE (class_id,session_id,resource_id)=(?,?,?)",
                   (status,*key))
        db.execute("INSERT OR REPLACE INTO study_checks VALUES(?,?,?,?)",(*key,datetime.now(WIB).isoformat()))


def save_availability(db,item,state):
    with db:
        db.execute("""INSERT INTO study_resource_availability VALUES(?,?,?,?,?)
            ON CONFLICT(class_id,session_id,resource_id) DO UPDATE SET
            state=excluded.state,observed_at=excluded.observed_at""",
            (item["class_id"],item["session_id"],item["resource_id"],state,datetime.now(WIB).isoformat()))


def check_selected(db,directory,settings,selection,*,mark_reviewed=False):
    items = [r for r in queue(db,include_completed=True,active_only=mark_reviewed)
             if "/".join((r["class_id"],r["session_id"],r["resource_id"]))==selection]
    require(len(items)==1,"Selected material is no longer in the current classroom catalog.")
    item, = items
    with verified_page(directory,settings,visible=mark_reviewed) as page:
        rows = classroom(page,item,db)
        row = match_item(rows,item)
        require(row is not None,"BINUS no longer lists this exact slide or video.")
        availability = study_availability(row)
        save_availability(db,item,availability)
        status = study_progress(row)
        if mark_reviewed and status!="Completed":
            require(availability=="Available","BINUS does not currently offer this material.")
            require(row.get("isAssessment") is False and row.get("resourceType") in ("Pdf","Document","Video"),
                    "This item has no verified classroom completion action.")
            require(status in ("Not started","In progress"),"BINUS could not verify current progress.")
            require(sum(r.get("name")==item["title"] and r.get("tabName")==item["kind"] for r in rows)==1,
                    "The classroom title is ambiguous.")
            card = material_card(page,item)
            table_row = card.locator("tr").filter(has=page.get_by_text(item["title"],exact=True))
            label = table_row.get_by_text("Mark as complete",exact=True)
            control = label.locator(":scope > div")
            require(table_row.count()==1 and label.count()==1 and control.count()==1 and control.is_visible()
                    and same_classroom(page.url,item),"This exact material has no verified Mark as complete control.")
            require(control.evaluate("e => getComputedStyle(e).cursor === 'pointer'",timeout=3000),
                    "BINUS is not offering an actionable completion control for this material.")
            control.evaluate("e => e.scrollIntoView({block:'center'})",timeout=3000)
            control.click(timeout=7000)
            for _ in range(2):
                live = match_item(classroom(page,item,db),item)
                status = study_progress(live) if live else "Unverified"
                if status=="Completed":
                    break
        save_result(db,item,status)
    print(f"{item['title']}\nBINUS status: {status}")
    return int(status=="Unverified" or (mark_reviewed and status!="Completed"))
