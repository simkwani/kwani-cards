#!/usr/bin/env python3
"""KWANI MAG 예약 게시 (GitHub Actions용).
queue/queue.json 에서 publish_at 이 지났고 status 가 'scheduled' 인 항목을 하나만 게시한다.
대표님이 승인한 항목만 queue 에 들어간다 (규칙.md 승인 원칙).
토큰은 GitHub Secrets(KWANI_MAG_TOKEN)에서만 읽고, 절대 출력하지 않는다.
"""
import json, os, re, sys, time, datetime, urllib.parse, urllib.request, urllib.error

GRAPH = "https://graph.facebook.com/v21.0"
QUEUE = os.path.join(os.path.dirname(__file__), "..", "queue", "queue.json")
TOKEN = os.environ.get("KWANI_MAG_TOKEN", "")
IG_ID = os.environ.get("KWANI_MAG_IG_ID", "")
UNAME = "kwani.mag"
DRY = os.environ.get("DRY_RUN") == "true"
LATE_LIMIT_H = 6  # 예정 시각보다 6시간 넘게 늦으면 올리지 않고 'missed'로 표시

def call(method, path, **params):
    params["access_token"] = TOKEN
    data = urllib.parse.urlencode(params).encode()
    url = f"{GRAPH}/{path}"
    req = urllib.request.Request(url if method == "POST" else url + "?" + data.decode(),
                                 data=data if method == "POST" else None, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        err = json.loads(e.read() or b"{}").get("error", {})
        raise RuntimeError(f"API 오류: {err.get('message')} (code {err.get('code')})")

def wait_ready(cid, label, tries=40, gap=3):
    for _ in range(tries):
        st = call("GET", cid, fields="status_code").get("status_code")
        if st == "FINISHED":
            return
        if st in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"{label} 처리 실패: {st}")
        time.sleep(gap)
    raise RuntimeError(f"{label} 처리 시간 초과")

def is_reel(item):
    return item.get("type") == "reel"

def check(item):
    cap, tags = item["caption"].strip(), re.findall(r"#\S+", item["hashtags"])
    urls = [item["video_url"]] if is_reel(item) else item["urls"]
    if not is_reel(item) and not 2 <= len(urls) <= 10: raise RuntimeError("캐러셀은 2~10장")
    if len(cap) > 2200: raise RuntimeError("캡션 2200자 초과")
    if re.findall(r"#\S+", cap): raise RuntimeError("캡션에 해시태그 있음")
    if len(tags) != 5: raise RuntimeError(f"해시태그 {len(tags)}개 — 정확히 5개여야 함")
    for u in urls:
        with urllib.request.urlopen(urllib.request.Request(u, method="HEAD"), timeout=30) as r:
            if r.status != 200: raise RuntimeError(f"파일 주소 오류 {u}")
    return urls, cap, tags

def make_reel(video_url, cap):
    """릴스 컨테이너를 만들고 영상 처리가 끝날 때까지 기다린다 (게시는 하지 않음)."""
    cid = call("POST", f"{IG_ID}/media", media_type="REELS", video_url=video_url,
               caption=cap, share_to_feed="true")["id"]
    wait_ready(cid, "릴스 영상", tries=60, gap=5)
    return cid

def publish(item):
    me = call("GET", IG_ID, fields="username")
    if me.get("username") != UNAME:
        raise RuntimeError("토큰과 계정이 맞지 않음 — 중단")
    urls, cap, tags = check(item)
    # 중복 방지: 최근 게시물에 같은 캡션 첫 줄이 있으면 다시 올리지 않음
    head = cap.splitlines()[0].strip()
    recent = call("GET", f"{IG_ID}/media", fields="caption,permalink", limit=5).get("data", [])
    for m in recent:
        if (m.get("caption") or "").strip().startswith(head):
            return m["id"], m.get("permalink"), "already-posted"
    if is_reel(item):
        cid = make_reel(urls[0], cap)
        pub = call("POST", f"{IG_ID}/media_publish", creation_id=cid)["id"]
        link = call("GET", pub, fields="permalink").get("permalink")
        try:
            call("POST", f"{pub}/comments", message=" ".join(tags)); comment = "ok"
        except RuntimeError as e:
            comment = f"FAILED: {e}"
        return pub, link, comment
    kids = []
    for i, u in enumerate(urls, 1):
        cid = call("POST", f"{IG_ID}/media", image_url=u, is_carousel_item="true")["id"]
        wait_ready(cid, f"이미지 {i}"); kids.append(cid)
    car = call("POST", f"{IG_ID}/media", media_type="CAROUSEL", children=",".join(kids), caption=cap)["id"]
    wait_ready(car, "캐러셀")
    pub = call("POST", f"{IG_ID}/media_publish", creation_id=car)["id"]
    link = call("GET", pub, fields="permalink").get("permalink")
    try:
        call("POST", f"{pub}/comments", message=" ".join(tags)); comment = "ok"
    except RuntimeError as e:
        comment = f"FAILED: {e}"
    return pub, link, comment

def dry_check():
    me = call("GET", IG_ID, fields="username")
    print("연결 계정:", me.get("username"), "(정상)" if me.get("username") == UNAME else "(다름! 중단)")
    q = json.load(open(QUEUE, encoding="utf-8"))
    for item in q["items"]:
        if item.get("status") == "scheduled":
            check(item)
            if is_reel(item):
                make_reel(item["video_url"], item["caption"].strip())
                print("점검 통과(릴스 영상 처리 완료, 게시 안 함):", item["id"], item["publish_at"])
            else:
                print("점검 통과:", item["id"], item["publish_at"])
    print("점검만 했고 게시하지 않았습니다.")

TOKEN_STATUS = os.path.join(os.path.dirname(__file__), "..", "queue", "token_status.json")

def record_token_status():
    """토큰 값은 남기지 않고 만료일·권한·유효 여부만 기록한다 (Claude가 확인용으로 읽음)."""
    try:
        r = call("GET", "debug_token", input_token=TOKEN).get("data", {})
        exp = r.get("expires_at") or 0
        st = {"valid": bool(r.get("is_valid")),
              "expires_at": datetime.datetime.fromtimestamp(exp, datetime.timezone.utc).isoformat()[:10] if exp else "never",
              "scopes": sorted(r.get("scopes", []))}
    except Exception as e:
        st = {"valid": False, "error": str(e)[:200]}
    old = None
    try: old = json.load(open(TOKEN_STATUS, encoding="utf-8"))
    except Exception: pass
    if old != st:
        json.dump(st, open(TOKEN_STATUS, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("토큰 상태:", st.get("valid"), "만료일", st.get("expires_at"))

def main():
    if not TOKEN or not IG_ID:
        print("KWANI_MAG_TOKEN / KWANI_MAG_IG_ID 가 아직 설정되지 않음 — 아무것도 하지 않음"); return
    record_token_status()
    if DRY:
        return dry_check()
    q = json.load(open(QUEUE, encoding="utf-8"))
    now = datetime.datetime.now(datetime.timezone.utc)
    changed = False
    for item in q["items"]:
        if item.get("status") != "scheduled":
            continue
        at = datetime.datetime.fromisoformat(item["publish_at"])
        if at > now:
            continue
        if (now - at).total_seconds() > LATE_LIMIT_H * 3600:
            item["status"] = "missed"; item["note"] = "예정 시각보다 6시간 넘게 늦어 올리지 않음"; changed = True
            continue
        item["status"] = "posting"
        try:
            pub, link, comment = publish(item)
            item.update(status="published", media_id=pub, permalink=link, comment=comment,
                        posted_at=now.isoformat(timespec="seconds"))
            print("게시 완료:", item["id"], link)
        except Exception as e:
            item.update(status="error", note=str(e)[:300])
            print("게시 실패:", item["id"], e)
        changed = True
        break  # 한 번 실행에 하나만
    if changed:
        json.dump(q, open(QUEUE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    else:
        print("올릴 차례인 게시물 없음")

if __name__ == "__main__":
    main()
