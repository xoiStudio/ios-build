#!/usr/bin/env python3
"""
PHÁT HÀNH APP STORE bằng App Store Connect API (chạy trong CI — repo CI giữ khoá, máy dev không có khoá).
BẢN GỐC: GameDevHub/build/ios/asc_release.py — đẩy sang repo CI bằng `gdh ios install-workflow`.

Đọc thư mục bundle (do `gdh ios release` dựng): appstore.json + screenshots/*.png (1320x2868) + iap_review.png.
Làm, theo thứ tự, idempotent (chạy lại an toàn):
  phiên bản (khớp build mới nhất VALID) · mô tả/từ khoá/URL · tên/tên phụ/privacy · danh mục · phân loại tuổi ·
  quyền nội dung · giá miễn phí + mọi quốc gia · ảnh chụp iPhone 6.9" · thông tin liên hệ cho reviewer (chép từ app mẫu) ·
  IAP (tạo, mô tả, giá, quốc gia, ảnh duyệt) · gắn build · gửi duyệt (nếu --submit và không có lỗi trước đó).
App Privacy (khai báo dữ liệu) KHÔNG có trong API công khai — phải điền trên web trước khi gửi duyệt.
"""
import argparse
import hashlib
import json
import os
import re
import sys
import time

import jwt
import requests

API = "https://api.appstoreconnect.apple.com"
ERRORS = []


def token():
    now = int(time.time())
    return jwt.encode({"iss": os.environ["ASC_ISSUER_ID"], "iat": now, "exp": now + 1100, "aud": "appstoreconnect-v1"},
                      os.environ["ASC_KEY_P8"], algorithm="ES256", headers={"kid": os.environ["ASC_KEY_ID"], "typ": "JWT"})


S = requests.Session()


def call(method, path, body=None, params=None, ok=(200, 201, 204), quiet=False):
    S.headers["Authorization"] = "Bearer " + token()
    r = S.request(method, path if path.startswith("http") else API + path, json=body, params=params, timeout=120)
    if r.status_code not in ok:
        msg = f"{method} {path} -> {r.status_code}: {r.text[:900]}"
        if not quiet:
            print("  ! " + msg)
        raise RuntimeError(msg)
    return r.json() if r.content else {}


def get(path, **params):
    return call("GET", path, params=params or None)


def step(name, fn):
    print(f"== {name}")
    try:
        return fn()
    except Exception as e:  # ghi lỗi, làm tiếp các bước khác
        ERRORS.append(f"{name}: {e}")
        print(f"  LỖI {name}: {e}")
        return None


def rel(t, i):
    return {"data": {"type": t, "id": i}}


def upload(create_path, create_type, rel_name, rel_type, rel_id, file_path):
    data = open(file_path, "rb").read()
    body = {"data": {"type": create_type, "attributes": {"fileName": os.path.basename(file_path), "fileSize": len(data)},
                     "relationships": {rel_name: rel(rel_type, rel_id)}}}
    res = call("POST", create_path, body)["data"]
    for op in res["attributes"]["uploadOperations"]:
        headers = {h["name"]: h["value"] for h in op.get("requestHeaders", [])}
        chunk = data[op["offset"]:op["offset"] + op["length"]]
        r = requests.request(op["method"], op["url"], data=chunk, headers=headers, timeout=300)
        if r.status_code >= 300:
            raise RuntimeError(f"upload {file_path} -> {r.status_code} {r.text[:300]}")
    call("PATCH", f"{create_path}/{res['id']}", {"data": {"type": create_type, "id": res["id"], "attributes": {
        "uploaded": True, "sourceFileChecksum": hashlib.md5(data).hexdigest()}}})
    return res["id"]


def all_pages(path, **params):
    out, url, p = [], path, dict(params, limit=200)
    while url:
        j = call("GET", url, params=p)
        out += j.get("data", [])
        url, p = j.get("links", {}).get("next"), None
    return out


def cancel_inflight(app_id, editable):
    """
    Huỷ đợt gửi duyệt đang treo (WAITING_FOR_REVIEW / IN_REVIEW / UNRESOLVED_ISSUES) để thay build khác vào CÙNG bản ghi
    phiên bản (app chưa phát hành lần nào: đổi versionString được). Mất chỗ trong hàng chờ ⇒ chỉ chạy khi tác giả đồng ý.
    Chờ tới khi phiên bản về trạng thái soạn được (thường DEVELOPER_REJECTED), tối đa ~10 phút.
    """
    subs = get(f"/v1/apps/{app_id}/reviewSubmissions", **{"filter[platform]": "IOS",
               "filter[state]": "WAITING_FOR_REVIEW,IN_REVIEW,UNRESOLVED_ISSUES"})["data"]
    if not subs:
        print("  (không có đợt gửi nào đang treo)")
        return
    for sub in subs:
        print(f"  huỷ reviewSubmission {sub['id']} ({sub['attributes'].get('state')})")
        call("PATCH", f"/v1/reviewSubmissions/{sub['id']}", {"data": {"type": "reviewSubmissions", "id": sub["id"],
             "attributes": {"canceled": True}}})
    for _ in range(60):
        vers = get(f"/v1/apps/{app_id}/appStoreVersions", **{"filter[platform]": "IOS", "limit": 10})["data"]
        states = [v["attributes"]["appStoreState"] for v in vers]
        if any(s in editable for s in states):
            print(f"  phiên bản soạn được lại: {states}")
            return
        time.sleep(10)
    raise RuntimeError(f"huỷ xong mà phiên bản chưa soạn được sau 10 phút: {states}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("bundle_dir")
    ap.add_argument("--submit", action="store_true")
    ap.add_argument("--build", default="",
                    help="số build phải dùng: chờ tới khi nó VALID (tối đa ~45 phút) thay vì lấy build VALID mới nhất")
    ap.add_argument("--replace-inflight", action="store_true",
                    help="huỷ đợt gửi đang chờ/đang duyệt rồi dùng lại chính bản ghi phiên bản đó cho build mới (tác giả phải đồng ý)")
    a = ap.parse_args()
    d = a.bundle_dir
    spec = json.load(open(os.path.join(d, "appstore.json"), encoding="utf-8"))
    if a.submit and "{VIDEO_URL}" in spec.get("review_notes", ""):
        sys.exit("review_notes còn chỗ trống {VIDEO_URL} — điền link video quay trên máy thật rồi mới gửi duyệt.")
    bundle = spec["bundle_id"]
    loc_name = spec.get("locale", "en-US")
    # "keep": ["age", "category", "availability", "price"] — app đã live thì KHÔNG ghi đè khai báo đang có.
    # Bước tuổi mặc định đặt mọi câu về NONE/false: Archer Duel đang khai lootBox + bạo lực hoạt hình FREQUENT (12+) sẽ bị xoá.
    keep = set(spec.get("keep") or [])
    bad = keep - {"age", "category", "availability", "price"}
    if bad:
        sys.exit(f"keep không hiểu: {sorted(bad)}")

    def step_unless_kept(key, name, fn):
        if key in keep:
            print(f"== {name}: giữ nguyên (keep)")
            return
        step(name, fn)

    app = get("/v1/apps", **{"filter[bundleId]": bundle})["data"][0]
    app_id = app["id"]
    print(f"app {app_id} {app['attributes']['name']}")

    # Build mới nhất đã xử lý xong — hoặc ĐÚNG số build được chỉ định (vừa tải lên thì Apple còn xử lý: chờ).
    q = {"filter[app]": app_id, "filter[processingState]": "VALID", "sort": "-uploadedDate", "limit": 5,
         "include": "preReleaseVersion"}
    if a.build:
        q["filter[version]"] = a.build
        if spec.get("version"):   # số build lặp lại giữa các phiên bản (2.1.2 build 4 và 2.2.0 build 4) -> phải lọc cả phiên bản
            q["filter[preReleaseVersion.version]"] = spec["version"]
    builds = get("/v1/builds", **q)
    for _ in range(270 if a.build else 0):
        if builds["data"]:
            break
        time.sleep(10)
        builds = get("/v1/builds", **q)
    if not builds["data"]:
        sys.exit(f"Chưa có build VALID{' số ' + a.build if a.build else ''} (đang xử lý hoặc chưa tải lên).")
    build = builds["data"][0]
    pre = {i["id"]: i for i in builds.get("included", [])}
    build_ver = pre[build["relationships"]["preReleaseVersion"]["data"]["id"]]["attributes"]["version"]
    print(f"build {build['attributes']['version']} (version {build_ver})")

    editable = ("PREPARE_FOR_SUBMISSION", "READY_FOR_REVIEW", "DEVELOPER_REJECTED", "REJECTED", "METADATA_REJECTED", "INVALID_BINARY")
    if a.replace_inflight:
        step("huỷ đợt gửi đang chờ duyệt", lambda: cancel_inflight(app_id, editable))
        if ERRORS:   # huỷ hỏng thì dừng — đừng để bước sau tự tạo bản ghi phiên bản mới
            sys.exit("Dừng: " + ERRORS[-1][:600])
    vers = get(f"/v1/apps/{app_id}/appStoreVersions", **{"filter[platform]": "IOS", "limit": 10})["data"]
    ver = next((v for v in vers if v["attributes"]["appStoreState"] in editable), None)
    if ver is None:
        ver = call("POST", "/v1/appStoreVersions", {"data": {"type": "appStoreVersions", "attributes": {
            "platform": "IOS", "versionString": build_ver}, "relationships": {"app": rel("apps", app_id)}}})["data"]
    vid = ver["id"]

    def version_attrs():
        attrs = {"copyright": spec.get("copyright", "2026 XOI GAME"), "releaseType": "AFTER_APPROVAL"}
        if ver["attributes"]["versionString"] != build_ver:
            attrs["versionString"] = build_ver
        call("PATCH", f"/v1/appStoreVersions/{vid}", {"data": {"type": "appStoreVersions", "id": vid, "attributes": attrs}})
    step("phiên bản " + build_ver, version_attrs)

    locs = get(f"/v1/appStoreVersions/{vid}/appStoreVersionLocalizations")["data"]
    vloc = next((l for l in locs if l["attributes"]["locale"] == loc_name), None)

    def version_loc():
        attrs = {k: spec[s] for k, s in (("description", "description"), ("keywords", "keywords"),
                                         ("promotionalText", "promotional_text"), ("supportUrl", "support_url"),
                                         ("marketingUrl", "marketing_url")) if spec.get(s)}
        # Bản cập nhật (app đã có bản live) bắt buộc có "What's New"; bản đầu tiên Apple từ chối trường này.
        # Điều kiện theo trạng thái (READY_FOR_SALE...) hụt với Marble Rush 1.5 ⇒ dùng: app có phiên bản nào KHÁC bản đang soạn.
        if spec.get("whats_new") and any(v["id"] != vid for v in vers):
            attrs["whatsNew"] = spec["whats_new"]
        print("  phiên bản:", [(v["attributes"].get("versionString"), v["attributes"].get("appStoreState")) for v in vers],
              "| whatsNew:", "có" if "whatsNew" in attrs else "không",
              "| ngôn ngữ:", [(l["attributes"]["locale"], l["id"][:8]) for l in locs])
        # Apple đòi whatsNew ở MỌI ngôn ngữ của phiên bản (vd app có ngôn ngữ chính khác en-US) ⇒ điền cùng nội dung.
        if "whatsNew" in attrs:
            for l in locs:
                if l["id"] != vloc["id"] and not l["attributes"].get("whatsNew"):
                    call("PATCH", f"/v1/appStoreVersionLocalizations/{l['id']}", {"data": {
                        "type": "appStoreVersionLocalizations", "id": l["id"], "attributes": {"whatsNew": attrs["whatsNew"]}}})
        call("PATCH", f"/v1/appStoreVersionLocalizations/{vloc['id']}",
             {"data": {"type": "appStoreVersionLocalizations", "id": vloc["id"], "attributes": attrs}})
    step("mô tả + từ khoá", version_loc)

    infos = get(f"/v1/apps/{app_id}/appInfos")["data"]
    info = next((i for i in infos if i["attributes"].get("appStoreState", i["attributes"].get("state")) not in
                 ("READY_FOR_DISTRIBUTION", "READY_FOR_SALE")), infos[0])
    iid = info["id"]

    def info_loc():
        il = get(f"/v1/appInfos/{iid}/appInfoLocalizations")["data"]
        l = next(x for x in il if x["attributes"]["locale"] == loc_name)
        call("PATCH", f"/v1/appInfoLocalizations/{l['id']}", {"data": {"type": "appInfoLocalizations", "id": l["id"],
             "attributes": {"name": spec["name"], "subtitle": spec["subtitle"], "privacyPolicyUrl": spec["privacy_url"]}}})
    step("tên + tên phụ + privacy", info_loc)

    def other_locales():
        """Các ngôn ngữ khác, từ appstore.json: {"locales": {"th": {"subtitle", "description", "keywords",
        "promotional_text", "whats_new", "name"}}}. Trường nào thiếu thì giữ nguyên trên ASC; ngôn ngữ chưa có thì tạo."""
        il = {x["attributes"]["locale"]: x for x in get(f"/v1/appInfos/{iid}/appInfoLocalizations")["data"]}
        vl = {x["attributes"]["locale"]: x for x in locs}
        update = any(v["id"] != vid for v in vers)
        for lc, t in spec["locales"].items():
            head = {k: t[k] for k in ("name", "subtitle") if t.get(k)}
            if lc in il:
                if head:
                    call("PATCH", f"/v1/appInfoLocalizations/{il[lc]['id']}", {"data": {
                        "type": "appInfoLocalizations", "id": il[lc]["id"], "attributes": head}})
            else:
                call("POST", "/v1/appInfoLocalizations", {"data": {"type": "appInfoLocalizations", "attributes": {
                    "locale": lc, "name": spec["name"], "privacyPolicyUrl": spec["privacy_url"], **head},
                    "relationships": {"appInfo": rel("appInfos", iid)}}})
            body = {k: t[f] for k, f in (("description", "description"), ("keywords", "keywords"),
                                         ("promotionalText", "promotional_text")) if t.get(f)}
            if update and t.get("whats_new"):
                body["whatsNew"] = t["whats_new"]
            if lc not in vl:   # tạo appInfoLocalization có thể tự sinh bản dịch của phiên bản
                fresh = get(f"/v1/appStoreVersions/{vid}/appStoreVersionLocalizations")["data"]
                vl.update({x["attributes"]["locale"]: x for x in fresh})
            if lc in vl:
                if spec.get("support_url"):   # bản dịch Apple tự sinh KHÔNG có supportUrl -> gửi duyệt 409 ATTRIBUTE.REQUIRED
                    body["supportUrl"] = spec["support_url"]
                call("PATCH", f"/v1/appStoreVersionLocalizations/{vl[lc]['id']}", {"data": {
                    "type": "appStoreVersionLocalizations", "id": vl[lc]["id"], "attributes": body}})
                sets = get(f"/v1/appStoreVersionLocalizations/{vl[lc]['id']}/appScreenshotSets")["data"]
                note = f", CÓ {len(sets)} bộ ảnh riêng (không theo ảnh {loc_name})" if sets else ""
            else:
                call("POST", "/v1/appStoreVersionLocalizations", {"data": {"type": "appStoreVersionLocalizations",
                     "attributes": {"locale": lc, "supportUrl": spec.get("support_url"), **body},
                     "relationships": {"appStoreVersion": rel("appStoreVersions", vid)}}})
                note = " (mới)"
            print(f"  + {lc}: {', '.join([*head, *body])}{note}")
    if spec.get("locales"):
        step(f"{len(spec['locales'])} ngôn ngữ khác", other_locales)

    def category():
        # primary_category (mặc định GAMES — game cũ giữ nguyên); danh mục khác (vd EDUCATION cho app trẻ em) không có
        # danh mục con ⇒ không gửi primarySubcategoryOne.
        primary = spec.get("primary_category", "GAMES")
        rels = {"primaryCategory": rel("appCategories", primary),
                "secondaryCategory": rel("appCategories", spec.get("secondary_category", "ENTERTAINMENT"))}
        if primary == "GAMES":
            want = spec.get("subcategory", "GAMES_PUZZLE")
            cur = {}
            for k in ("primarySubcategoryOne", "primarySubcategoryTwo"):
                cur[k] = (get(f"/v1/appInfos/{iid}/{k}").get("data") or {}).get("id")
            print(f"  danh mục con đang có: {cur}")
            # Đã nằm ở ô Hai mà gửi lại vào ô Một ⇒ 409 "may not select the same category twice" (Marble Rush 2026-12-26).
            if want not in cur.values():
                rels["primarySubcategoryOne"] = rel("appCategories", want)
        call("PATCH", f"/v1/appInfos/{iid}", {"data": {"type": "appInfos", "id": iid, "relationships": rels}})
    step_unless_kept("category", "danh mục", category)

    def age():
        decl = get(f"/v1/appInfos/{iid}/ageRatingDeclaration")["data"]
        enums = {"alcoholTobaccoOrDrugUseOrReferences", "contests", "gamblingSimulated", "horrorOrFearThemes",
                 "matureOrSuggestiveThemes", "medicalOrTreatmentInformation", "profanityOrCrudeHumor",
                 "sexualContentGraphicAndNudity", "sexualContentOrNudity", "violenceCartoonOrFantasy", "violenceRealistic",
                 "violenceRealisticProlongedGraphicOrSadistic", "gunsOrOtherWeapons"}
        attrs = {}
        for k, v in decl["attributes"].items():
            if k in enums:
                attrs[k] = (spec.get("age_rating") or {}).get(k, "NONE")   # ghi đè từ appstore.json: {"age_rating": {"violenceCartoonOrFantasy": "INFREQUENT_OR_MILD"}}
            elif k == "advertising":
                attrs[k] = bool(spec.get("advertising", True))   # game có quảng cáo; app trẻ em không QC đặt false
            elif isinstance(v, bool) or (v is None and k in ("gambling", "unrestrictedWebAccess", "lootBox",
                                                                "messagingAndChat", "userGeneratedContent", "parentalControls",
                                                                "ageAssurance", "healthOrWellnessTopics",
                                                                "datingAndRelationships", "sharedLocation")):
                attrs[k] = (spec.get("age_rating") or {}).get(k) is True   # vd. "lootBox": true cho game bán hộp ngẫu nhiên
        if spec.get("kids_age_band"):   # Kids Category: FIVE_AND_UNDER | SIX_TO_EIGHT | NINE_TO_ELEVEN
            attrs["kidsAgeBand"] = spec["kids_age_band"]
        # Apple thêm câu hỏi mới theo thời gian (vd. socialMedia 2026) ⇒ báo thiếu thuộc tính nào thì điền "không" rồi thử lại.
        for _ in range(12):
            try:
                call("PATCH", f"/v1/ageRatingDeclarations/{decl['id']}",
                     {"data": {"type": "ageRatingDeclarations", "id": decl["id"], "attributes": attrs}}, quiet=True)
                return
            except RuntimeError as e:
                m = re.search(r"attribute '(\w+)'", str(e))
                if not m or m.group(1) in attrs:
                    raise
                attrs[m.group(1)] = "NONE" if m.group(1) in enums else False
                print(f"  + {m.group(1)}={attrs[m.group(1)]}")
        raise RuntimeError("phân loại tuổi: quá nhiều thuộc tính thiếu")
    step_unless_kept("age", "phân loại tuổi", age)

    def content_rights():
        # App đã live thì Apple khoá trường này theo trạng thái (409 INVALID_STATE, Last Tower 1.1.0) ⇒ khai rồi thì giữ.
        cur = app["attributes"].get("contentRightsDeclaration")
        if cur:
            print(f"  (đã khai {cur}, giữ nguyên)")
            return
        call("PATCH", f"/v1/apps/{app_id}", {"data": {"type": "apps", "id": app_id, "attributes": {
            "contentRightsDeclaration": "DOES_NOT_USE_THIRD_PARTY_CONTENT"}}})
    step("quyền nội dung", content_rights)

    territories = [t["id"] for t in all_pages("/v1/territories")]

    def price_free():
        pts = all_pages(f"/v1/apps/{app_id}/appPricePoints", **{"filter[territory]": "USA"})
        p0 = next(p for p in pts if float(p["attributes"]["customerPrice"]) == 0)
        call("POST", "/v1/appPriceSchedules", {"data": {"type": "appPriceSchedules", "relationships": {
            "app": rel("apps", app_id), "baseTerritory": rel("territories", "USA"),
            "manualPrices": {"data": [{"type": "appPrices", "id": "${p0}"}]}}},
            "included": [{"type": "appPrices", "id": "${p0}", "attributes": {"startDate": None},
                          "relationships": {"appPricePoint": rel("appPricePoints", p0["id"])}}]})
    step_unless_kept("price", "giá miễn phí", price_free)

    # China mainland: app mới mở CHN thì gửi duyệt bị chặn 409 "...compliance.form.SECURITYASF395E...NEW_APP_SUBMISSION_BLOCK"
    # (Security Assessment + giấy phép game Trung Quốc) ⇒ app mới không mở CHN.
    app_territories = [t for t in territories if t != "CHN"]

    def availability():
        try:   # app mới: phải khai ĐỦ mọi nước (CHN = false), thiếu một nước là 409
            call("POST", "/v2/appAvailabilities", {"data": {"type": "appAvailabilities",
                 "attributes": {"availableInNewTerritories": True},
                 "relationships": {"app": rel("apps", app_id), "territoryAvailabilities": {"data": [
                     {"type": "territoryAvailabilities", "id": f"${{t{i}}}"} for i in range(len(territories))]}}},
                 "included": [{"type": "territoryAvailabilities", "id": f"${{t{i}}}", "attributes": {"available": t != "CHN"},
                               "relationships": {"territory": rel("territories", t)}} for i, t in enumerate(territories)]},
                 quiet=True)
        except RuntimeError as e:
            if "409" not in str(e):
                raise
            # App tạo từ trước (còn mở China mainland) -> Apple chặn gửi duyệt bằng form PPM chỉ áp cho CHN
            # (SECURITY / AIGENERATE ... NEW_APP_SUBMISSION_BLOCK). Tắt riêng CHN, giữ nguyên các nước khác.
            avail = get(f"/v1/apps/{app_id}/appAvailabilityV2")["data"]["id"]
            tas = all_pages(f"/v2/appAvailabilities/{avail}/territoryAvailabilities", include="territory")
            chn = [t for t in tas if t["relationships"]["territory"]["data"]["id"] == "CHN" and t["attributes"].get("available")]
            for t in chn:
                call("PATCH", f"/v1/territoryAvailabilities/{t['id']}", {"data": {"type": "territoryAvailabilities",
                     "id": t["id"], "attributes": {"available": False}}})
            print(f"  (đã có, giữ nguyên{'; tắt China mainland' if chn else ''})")
    step_unless_kept("availability", f"mở {len(app_territories)} quốc gia (trừ China mainland)", availability)

    def screenshots(folder="screenshots", display="APP_IPHONE_67"):
        shots = sorted(f for f in os.listdir(os.path.join(d, folder)) if f.lower().endswith(".png"))
        sets = get(f"/v1/appStoreVersionLocalizations/{vloc['id']}/appScreenshotSets")["data"]
        sset = next((s for s in sets if s["attributes"]["screenshotDisplayType"] == display), None)
        if sset is None:
            sset = call("POST", "/v1/appScreenshotSets", {"data": {"type": "appScreenshotSets",
                        "attributes": {"screenshotDisplayType": display},
                        "relationships": {"appStoreVersionLocalization": rel("appStoreVersionLocalizations", vloc["id"])}}})["data"]
        olds = get(f"/v1/appScreenshotSets/{sset['id']}/appScreenshots")["data"]
        # Đủ ảnh, đúng tên, không cái nào FAILED ⇒ giữ nguyên (ảnh đang xử lý mà xoá đi tải lại là Apple xử lý lại từ đầu).
        if len(olds) == len(shots[:10]) and all(o["attributes"].get("fileName") == f and
                                                (o["attributes"].get("assetDeliveryState") or {}).get("state") != "FAILED"
                                                for o, f in zip(olds, shots[:10])):
            print("  (đã đủ ảnh, giữ nguyên)")
            return
        for old in olds:
            call("DELETE", f"/v1/appScreenshots/{old['id']}")
        for f in shots[:10]:
            upload("/v1/appScreenshots", "appScreenshots", "appScreenshotSet", "appScreenshotSets", sset["id"],
                   os.path.join(d, folder, f))
            print("  + " + f)
    step("ảnh chụp iPhone 6.9\"", screenshots)
    if os.path.isdir(os.path.join(d, "screenshots_ipad")):   # app iPhone + iPad: App Store bắt bộ ảnh iPad 13"
        step("ảnh chụp iPad 13\"", lambda: screenshots("screenshots_ipad", "APP_IPAD_PRO_3GEN_129"))

    review_detail_id = []

    def review_detail():
        tpl_app = get("/v1/apps", **{"filter[bundleId]": spec.get("review_contact_from", "com.xoigame.stickmanarcherduel")})["data"][0]
        contact = None
        for v in get(f"/v1/apps/{tpl_app['id']}/appStoreVersions", limit=5)["data"]:
            try:
                rd = get(f"/v1/appStoreVersions/{v['id']}/appStoreReviewDetail")["data"]
            except RuntimeError:
                continue
            if rd and rd["attributes"].get("contactEmail"):
                contact = {k: rd["attributes"][k] for k in ("contactFirstName", "contactLastName", "contactPhone", "contactEmail")}
                break
        if not contact:
            raise RuntimeError("không lấy được liên hệ reviewer từ app mẫu")
        attrs = dict(contact, demoAccountRequired=False, notes=spec.get("review_notes", ""))
        try:
            mine = get(f"/v1/appStoreVersions/{vid}/appStoreReviewDetail")["data"]
        except RuntimeError:
            mine = None
        if mine:
            call("PATCH", f"/v1/appStoreReviewDetails/{mine['id']}",
                 {"data": {"type": "appStoreReviewDetails", "id": mine["id"], "attributes": attrs}})
        else:
            mine = call("POST", "/v1/appStoreReviewDetails", {"data": {"type": "appStoreReviewDetails", "attributes": attrs,
                        "relationships": {"appStoreVersion": rel("appStoreVersions", vid)}}})["data"]
        review_detail_id.append(mine["id"])
    step("liên hệ reviewer", review_detail)

    def review_video():
        """Video quay trên máy thật (Apple 2.1 Information Needed) — đính kèm App Review Information. Trùng tên + cỡ thì giữ."""
        vids = sorted(f for f in os.listdir(d) if f.lower().startswith("review_video"))
        olds = get(f"/v1/appStoreReviewDetails/{review_detail_id[0]}/appStoreReviewAttachments")["data"]
        if not vids:
            print(f"  (bundle không có video; đang đính kèm {len(olds)} tệp)")
            return len(olds)
        path = os.path.join(d, vids[0])
        size = os.path.getsize(path)
        if any(o["attributes"].get("fileName") == vids[0] and o["attributes"].get("fileSize") == size for o in olds):
            print("  (video đã đính kèm, giữ nguyên)")
            return len(olds)
        for o in olds:
            call("DELETE", f"/v1/appStoreReviewAttachments/{o['id']}")
        upload("/v1/appStoreReviewAttachments", "appStoreReviewAttachments", "appStoreReviewDetail", "appStoreReviewDetails",
               review_detail_id[0], path)
        print(f"  + {vids[0]} ({size // 1024} KB)")
        return 1
    attached = step("video cho reviewer", review_video) if review_detail_id else 0
    if a.submit and spec.get("require_review_video") and not attached:
        ERRORS.append("require_review_video: chưa có video đính kèm cho reviewer (đặt review_video trong appstore.json)")

    iap_ids = []
    iap_state = {}

    def iaps():
        existing = {i["attributes"]["productId"]: i for i in all_pages(f"/v1/apps/{app_id}/inAppPurchasesV2")}
        for it in spec.get("iaps", []):
            pid = it["product_id"]
            print(f"  IAP {pid}")
            iap = existing.get(pid) or call("POST", "/v2/inAppPurchases", {"data": {"type": "inAppPurchases", "attributes": {
                "name": it["reference_name"], "productId": pid, "inAppPurchaseType": it["type"],
                "reviewNote": it.get("review_note", "Unlocks in-game content. Open the shop from the main menu.")},
                "relationships": {"app": rel("apps", app_id)}}})["data"]
            iap_id = iap["id"]
            iap_ids.append(iap_id)
            iap_state[iap_id] = iap["attributes"].get("state")
            if pid in existing and iap_state[iap_id] not in ("APPROVED", "WAITING_FOR_REVIEW", "IN_REVIEW"):
                # IAP bị kéo ra khỏi đợt gửi (DEVELOPER_REJECTED / MISSING_METADATA): ghi lại ghi chú duyệt để Apple tính lại trạng thái.
                call("PATCH", f"/v2/inAppPurchases/{iap_id}", {"data": {"type": "inAppPurchases", "id": iap_id, "attributes": {
                    "reviewNote": it.get("review_note", "Unlocks in-game content. Open the shop from the main menu.")}}})
            locs_ = get(f"/v2/inAppPurchases/{iap_id}/inAppPurchaseLocalizations")["data"]
            if not any(l["attributes"]["locale"] == loc_name for l in locs_):
                call("POST", "/v1/inAppPurchaseLocalizations", {"data": {"type": "inAppPurchaseLocalizations", "attributes": {
                    "locale": loc_name, "name": it["display_name"], "description": it["description"]},
                    "relationships": {"inAppPurchaseV2": rel("inAppPurchases", iap_id)}}})
            elif it.get("update_text"):   # sửa chữ của IAP đã có: chỉ khi appstore.json nói rõ
                l = next(l for l in locs_ if l["attributes"]["locale"] == loc_name)
                now = {"name": l["attributes"].get("name"), "description": l["attributes"].get("description")}
                want = {"name": it["display_name"], "description": it["description"]}
                print(f"    đang ghi: {now} · trạng thái {iap_state[iap_id]}/{l['attributes'].get('state')}")
                if now != want:
                    call("PATCH", f"/v1/inAppPurchaseLocalizations/{l['id']}", {"data": {
                        "type": "inAppPurchaseLocalizations", "id": l["id"], "attributes": want}})
                    iap_state[iap_id] = get(f"/v2/inAppPurchases/{iap_id}")["data"]["attributes"].get("state")
                    print(f"    -> {want} · trạng thái {iap_state[iap_id]}")
            if it.get("keep_price"):
                continue
            try:
                pts = all_pages(f"/v2/inAppPurchases/{iap_id}/pricePoints", **{"filter[territory]": "USA"})
                pp = next(p for p in pts if abs(float(p["attributes"]["customerPrice"]) - float(it["price"])) < 0.001)
                call("POST", "/v1/inAppPurchasePriceSchedules", {"data": {"type": "inAppPurchasePriceSchedules",
                     "relationships": {"inAppPurchase": rel("inAppPurchases", iap_id), "baseTerritory": rel("territories", "USA"),
                                       "manualPrices": {"data": [{"type": "inAppPurchasePrices", "id": "${p}"}]}}},
                     "included": [{"type": "inAppPurchasePrices", "id": "${p}", "attributes": {"startDate": None},
                                   "relationships": {"inAppPurchasePricePoint": rel("inAppPurchasePricePoints", pp["id"])}}]})
            except RuntimeError as e:
                ERRORS.append(f"giá IAP {pid}: {e}")
            try:
                call("POST", "/v1/inAppPurchaseAvailabilities", {"data": {"type": "inAppPurchaseAvailabilities",
                     "attributes": {"availableInNewTerritories": True},
                     "relationships": {"inAppPurchase": rel("inAppPurchases", iap_id),
                                       "availableTerritories": {"data": [{"type": "territories", "id": t} for t in territories]}}}},
                     quiet=True)
            except RuntimeError as e:
                if "409" not in str(e):
                    ERRORS.append(f"quốc gia IAP {pid}: {e}")
            shot = os.path.join(d, "iap_review.png")
            if os.path.exists(shot):
                try:
                    has = get(f"/v2/inAppPurchases/{iap_id}/appStoreReviewScreenshot").get("data")
                except RuntimeError:
                    has = None
                if not has:
                    upload("/v1/inAppPurchaseAppStoreReviewScreenshots", "inAppPurchaseAppStoreReviewScreenshots",
                           "inAppPurchaseV2", "inAppPurchases", iap_id, shot)
    step("IAP", iaps)

    step("gắn build", lambda: call("PATCH", f"/v1/appStoreVersions/{vid}/relationships/build",
                                   {"data": {"type": "builds", "id": build["id"]}}))

    if not a.submit:
        print("\nKhông gửi duyệt (thiếu --submit).")
    elif ERRORS:
        print("\nKHÔNG gửi duyệt vì còn lỗi ở trên.")
    else:
        def wait_assets():
            """Ảnh vừa tải lên còn 'Asset is being processed' thì gửi duyệt bị 409 — chờ tối đa ~15 phút."""
            for _ in range(90):
                sets = get(f"/v1/appStoreVersionLocalizations/{vloc['id']}/appScreenshotSets")["data"]
                states = [(x["attributes"].get("assetDeliveryState") or {}).get("state")
                          for st in sets for x in get(f"/v1/appScreenshotSets/{st['id']}/appScreenshots")["data"]]   # gồm cả bộ iPad
                if all(st == "COMPLETE" for st in states):
                    print(f"  ảnh xử lý xong ({len(states)})")
                    return
                if any(st == "FAILED" for st in states):
                    raise RuntimeError(f"Apple xử lý ảnh FAILED: {states}")
                time.sleep(10)
            raise RuntimeError("ảnh chưa xử lý xong sau 15 phút")
        step("chờ Apple xử lý ảnh", wait_assets)

        def submit():
            subs = get(f"/v1/apps/{app_id}/reviewSubmissions", **{"filter[platform]": "IOS", "filter[state]": "READY_FOR_REVIEW"})["data"]
            sub = subs[0] if subs else call("POST", "/v1/reviewSubmissions", {"data": {"type": "reviewSubmissions",
                                            "attributes": {"platform": "IOS"}, "relationships": {"app": rel("apps", app_id)}}})["data"]
            try:
                call("POST", "/v1/reviewSubmissionItems", {"data": {"type": "reviewSubmissionItems", "relationships": {
                    "reviewSubmission": rel("reviewSubmissions", sub["id"]), "appStoreVersion": rel("appStoreVersions", vid)}}})
            except RuntimeError as e:
                if "409" not in str(e) or "already" not in str(e).lower():
                    raise
            fails = []
            for iap_id in iap_ids:   # IAP chưa duyệt PHẢI đi cùng phiên bản (Guideline 3.1.1) — gửi hỏng thì KHÔNG gửi phiên bản
                if iap_state.get(iap_id) in ("APPROVED", "WAITING_FOR_REVIEW", "IN_REVIEW"):
                    continue
                try:
                    call("POST", "/v1/inAppPurchaseSubmissions", {"data": {"type": "inAppPurchaseSubmissions",
                         "relationships": {"inAppPurchaseV2": rel("inAppPurchases", iap_id)}}}, quiet=True)
                    print(f"  + IAP {iap_id}")
                except RuntimeError as e:
                    if "already" in str(e).lower():
                        continue
                    # "no pending version": đợt gửi trước bị huỷ (--replace-inflight) kéo IAP ra theo, cũng phải thêm như một item (2026-12-28, FindNumber).
                    if "MUST_BE_SUBMITTED_ON_VERSION" in str(e) or "no pending version" in str(e):
                        # IAP ĐẦU TIÊN của app (mỗi loại) không gửi riêng được: phải là một item trong CÙNG đợt
                        # reviewSubmission với phiên bản (quan hệ inAppPurchaseVersion). Đo được 2026-12-05 (Duckling Rush).
                        try:
                            ver = get(f"/v2/inAppPurchases/{iap_id}/versions")["data"][0]["id"]
                            call("POST", "/v1/reviewSubmissionItems", {"data": {"type": "reviewSubmissionItems", "relationships": {
                                "reviewSubmission": rel("reviewSubmissions", sub["id"]),
                                "inAppPurchaseVersion": rel("inAppPurchaseVersions", ver)}}}, quiet=True)
                            print(f"  + IAP {iap_id} (item của đợt gửi)")
                            continue
                        except RuntimeError as e2:
                            e = RuntimeError(f"{e} | thêm item inAppPurchaseVersion hỏng: {e2} — làm tay qua /iris trong trang ASC "
                                             "(pattern hub 'them IAP vao dot gui nhap bang API')")
                    state = get(f"/v2/inAppPurchases/{iap_id}")["data"]["attributes"].get("state")
                    fails.append(f"IAP {iap_id} ({state}): {str(e)[:900]}")
            if fails:
                raise RuntimeError("không gửi kèm được IAP — dừng, chưa gửi phiên bản: " + " | ".join(fails))
            call("PATCH", f"/v1/reviewSubmissions/{sub['id']}", {"data": {"type": "reviewSubmissions", "id": sub["id"],
                 "attributes": {"submitted": True}}})
            print("  ĐÃ GỬI DUYỆT")
        step("gửi duyệt", submit)

    print("\n=== KẾT QUẢ ===")
    if ERRORS:
        for e in ERRORS:
            print(" - " + e[:600])
        sys.exit(1)
    print("OK")


if __name__ == "__main__":
    main()
