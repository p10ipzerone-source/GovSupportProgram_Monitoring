"""지원사업 공고 수집기
GitHub Actions에서 주기적으로 실행되어 data.json을 갱신한다.
- RIPC(pms.ripc.org) 지원사업 공고
- 수출바우처(exportvoucher.com) 공지
- 기업마당(bizinfo.go.kr) 키워드 검색 (마감 제외)
각 사이트 원본 HTML은 debug/ 폴더에 저장 (파서 점검용).
"""
import json
import os
import re
import sys
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlencode

import requests
from bs4 import BeautifulSoup

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).parent
DATA = ROOT / "data.json"
DEBUG = ROOT / "debug"
DEBUG.mkdir(exist_ok=True)

# ───────── 설정 ─────────
# 기업마당 검색 키워드 (공고명 검색, 마감 공고 제외)
BIZINFO_KEYWORDS = [
    "창업성장기술개발",
    "발굴육성",
    "TIPS",
    "글로벌 기업",
    "데이터바우처",
    "AI 바우처",
]

def load_keywords():
    """페이지에서 편집한 키워드(state.json)를 우선 사용."""
    try:
        st = json.loads((ROOT / "state.json").read_text(encoding="utf-8"))
        kws = [k.strip() for k in (st.get("keywords") or {}).get("bizinfo") or [] if k and k.strip()]
        if kws:
            return list(dict.fromkeys(kws))
    except Exception:
        pass
    return BIZINFO_KEYWORDS


KEYWORDS = load_keywords()

RIPC_LIST = "https://pms.ripc.org/pms/biz/applicant/notice/list.do"
EXPORT_LIST = "https://www.exportvoucher.com/portal/board/boardList?bbs_id=1"
BIZINFO_LIST = "https://www.bizinfo.go.kr/sii/siia/selectSIIA200View.do"
BIZINFO_API = "https://www.bizinfo.go.kr/uss/rss/bizinfoApi.do"  # 선택: BIZINFO_KEY 시크릿 있을 때

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
    ),
    "Accept-Language": "ko-KR,ko;q=0.9",
}

S = requests.Session()
S.headers.update(HEADERS)


# ───────── 공통 유틸 ─────────
def now_kst():
    return datetime.now(KST)


def save_debug(name, text):
    (DEBUG / f"{name}.html").write_text(text, encoding="utf-8")


def get(url, **kw):
    r = S.get(url, timeout=30, **kw)
    r.raise_for_status()
    if not r.encoding or r.encoding.lower() == "iso-8859-1":
        r.encoding = r.apparent_encoding
    return r


def clean(s):
    return re.sub(r"\s+", " ", s or "").strip()


DATE_RE = re.compile(r"(20\d{2})[.\-/년 ]\s*(\d{1,2})[.\-/월 ]\s*(\d{1,2})")


def dates_in(text):
    out = []
    for y, m, d in DATE_RE.findall(text or ""):
        try:
            out.append(datetime(int(y), int(m), int(d)).strftime("%Y-%m-%d"))
        except ValueError:
            pass
    return out


HEADER_MAP = [  # (표준키, 헤더에 포함될 단어들)
    ("title", ["제목", "사업명", "공고명"]),
    ("period", ["기간"]),
    ("status", ["상태"]),
    ("type", ["사업형태", "지원분야", "구분", "분류", "유형"]),
    ("center", ["센터", "지역"]),
    ("org", ["소관", "수행기관", "주관", "기관"]),
    ("date", ["등록일", "작성일", "게시일"]),
    ("no", ["번호"]),
    ("views", ["조회"]),
]


def norm_header(h):
    for key, words in HEADER_MAP:
        if any(w in h for w in words):
            return key
    return h


JS_ARGS = re.compile(r"""['"]([^'"]+)['"]|(\d+)""")


def parse_tables(soup, base):
    """페이지의 모든 표를 행 단위 dict로 변환."""
    rows = []
    for table in soup.find_all("table"):
        ths = [clean(th.get_text()) for th in table.select("thead th")] or [
            clean(th.get_text()) for th in table.select("tr th")
        ]
        keys = [norm_header(h) for h in ths]
        body = table.find("tbody") or table
        for tr in body.find_all("tr"):
            tds = tr.find_all("td")
            if len(tds) < 3:
                continue
            item = {}
            for i, td in enumerate(tds):
                k = keys[i] if i < len(keys) else (norm_header(td.get("data-label")) if td.get("data-label") else f"col{i}")
                v = clean(td.get_text(" "))
                item[k] = f"{item[k]} / {v}" if item.get(k) and v else (item.get(k) or v)
            a = tr.find("a")
            link, js = None, None
            if a:
                href = a.get("href", "")
                onclick = a.get("onclick", "") or tr.get("onclick", "")
                if href and not href.startswith(("#", "javascript")):
                    link = urljoin(base, href)
                else:
                    src = onclick or href
                    if src:
                        js = src
                if not item.get("title"):
                    item["title"] = clean(a.get_text(" "))
            elif tr.get("onclick"):
                js = tr.get("onclick")
            item["_link"] = link
            item["_js"] = js
            rows.append(item)
    return rows


def deadline_of(period_text):
    ds = dates_in(period_text)
    return ds[-1] if ds else None


def start_of(period_text):
    ds = dates_in(period_text)
    return ds[0] if len(ds) >= 2 else None


# ───────── 1. RIPC ─────────
RIPC_BASE = "https://pms.ripc.org"
RIPC_API = RIPC_BASE + "/pms/biz/applicant/notice/getNoticeList.do"
RIPC_STATUS = {"NST001": "공고중", "NST002": "작성중", "NST003": "공고종료"}


def ripc_post(url, data, tries=4):
    """응답이 커서 중간에 끊기는 경우가 있어 재시도."""
    import time
    last = None
    for i in range(tries):
        try:
            r = S.post(url, data=data, timeout=60,
                       headers={"Referer": RIPC_LIST, "X-Requested-With": "XMLHttpRequest"})
            r.raise_for_status()
            return r.json()
        except Exception as e:
            last = e
            time.sleep(2 + i * 3)
    raise last


PAGE = 20  # 공고 1건이 약 35KB라 작게 나눠 받음


def scrape_ripc():
    """목록은 getNoticeList.do(JSON)로 채워짐. 올해 + 내년 사업연도 조회."""
    out = {"items": [], "meta": {}}
    r = get(RIPC_LIST)  # 세션 쿠키
    save_debug("ripc_list", r.text)
    year = now_kst().year
    seen, errors = set(), []
    for biz_year in (year, year + 1):
        page = 1
        while page <= 30:
            try:
                data = ripc_post(RIPC_API, {
                    "noticeTitle": "", "bizYear": biz_year, "centerCode": "", "bizCategory1": "",
                    "recordCountPerPage": PAGE, "currentPageNo": page,
                    "noticeGroupCode": "NGR001", "noticeCode": "NST000",
                })
            except Exception as e:
                errors.append(f"{biz_year}년 {page}p: {type(e).__name__}")
                page += 1
                continue
            res = data.get("result") or {}
            rows = res.get("noticeList") or []
            if page == 1 and biz_year == year and rows:
                (DEBUG / "ripc_api_sample.json").write_text(
                    json.dumps({k: rows[0].get(k) for k in (
                        "noticeNo", "centerName", "bizCategory1Name", "noticeTitle",
                        "startDateStr", "endDateStr", "noticeCode", "noticeSeq", "bizYear")},
                        ensure_ascii=False, indent=1), encoding="utf-8")
            for n in rows:
                if n.get("noticeCode") == "NST002":
                    continue
                key = f"{n.get('bizYear')}-{n.get('noticeSeq')}"
                if key in seen:
                    continue
                seen.add(key)
                period = f"{n.get('startDateStr', '')} ~ {n.get('endDateStr', '')}"
                out["items"].append({
                    "id": key,
                    "no": n.get("noticeNo", ""),
                    "title": clean(n.get("noticeTitle")),
                    "type": clean(n.get("bizCategory1Name")),
                    "center": clean(n.get("centerName")),
                    "status": RIPC_STATUS.get(n.get("noticeCode"), ""),
                    "period": period,
                    "start": start_of(period),
                    "deadline": deadline_of(period),
                    "link": f"{RIPC_BASE}/pms/biz/applicant/notice/info.do?noticeSeq={n.get('noticeSeq')}&bizYear={n.get('bizYear')}",
                })
            total = int(res.get("totalRecordCount") or 0)
            if page * PAGE >= total or not rows:
                break
            page += 1
    if errors and not out["items"]:
        raise RuntimeError("RIPC 전부 실패: " + ", ".join(errors[:3]))
    if errors:
        out["meta"]["partial_errors"] = errors
    return out


# ───────── 2. 수출바우처 ─────────
def scrape_export():
    out = {"items": [], "meta": {}}
    seen = set()
    for page in (1, 2):
        url = EXPORT_LIST + (f"&pageNo={page}" if page > 1 else "")
        r = get(url)
        save_debug(f"export_list_p{page}", r.text)
        soup = BeautifulSoup(r.text, "html.parser")
        rows = parse_tables(soup, url)
        # 표가 아닌 ul/li 형태일 경우 대비
        if not rows:
            for li in soup.select("ul li"):
                a = li.find("a")
                if not a or len(clean(a.get_text())) < 8:
                    continue
                txt = clean(li.get_text(" "))
                ds = dates_in(txt)
                href = a.get("href", "")
                rows.append(
                    {
                        "title": clean(a.get_text(" ")),
                        "date": ds[0] if ds else "",
                        "_link": urljoin(url, href) if href and not href.startswith(("#", "javascript")) else None,
                        "_js": a.get("onclick") or (href if href.startswith("javascript") else None),
                    }
                )
        for x in rows:
            t = x.get("title")
            if not t or t in seen:
                continue
            seen.add(t)
            period = x.get("period", "")
            m = re.search(r"goDetail\((\d+)\)", x.get("_js") or "")
            nid = m.group(1) if m else None
            out["items"].append(
                {
                    "id": nid or t,
                    "title": t,
                    "type": x.get("type", ""),
                    "date": (dates_in(x.get("date", "")) or [""])[0],
                    "period": period,
                    "deadline": deadline_of(period) if period else None,
                    "notice": not x.get("no", "").isdigit(),
                    "link": x["_link"] or (
                        f"https://www.exportvoucher.com/portal/board/boardView?bbs_id=1&ntt_id={nid}"
                        if nid else EXPORT_LIST),
                    "js": x["_js"],
                }
            )
    return out


# ───────── 3. 기업마당 ─────────
def bizinfo_params(keyword, page=1):
    # 원래 링크의 파라미터를 빈 값까지 그대로 전달 (빠지면 서버가 500을 냄)
    return {
        "hashCode": "", "rowsSel": "6", "rows": "15", "cpage": str(page),
        "cat": "", "article_seq": "", "pblancId": "", "schPblancDiv": "",
        "schJrsdCodeTy": "", "schWntyAt": "", "schAreaDetailCodes": "",
        "schEndAt": "N",  # 마감 공고 제외
        "orderGb": "", "sort": "",
        "condition": "searchPblancNm",  # 공고명 검색
        "condition1": "AND", "preKeywords": "", "keyword": keyword,
    }


def bizinfo_fetch(keyword, page, slug, end_at="N"):
    """GET만 사용 (POST는 로그인 페이지로 튕김). 기업마당이 가끔 404를 돌려줘서 간격을 두고 재시도."""
    import time
    params = bizinfo_params(keyword, page)
    params["schEndAt"] = end_at
    hdr = {"Referer": BIZINFO_LIST}
    last = None
    for wait in (0, 4, 10):
        if wait:
            time.sleep(wait)
        try:
            r = S.get(BIZINFO_LIST, params=params, headers=hdr, timeout=30)
            r.encoding = r.encoding if r.encoding and r.encoding.lower() != "iso-8859-1" else r.apparent_encoding
            if page == 1 and end_at == "N":
                save_debug(f"bizinfo_{slug}_GET_{r.status_code}", r.text)
            if r.ok:
                return r
            last = f"GET {r.status_code}"
        except Exception as e:
            last = f"GET {type(e).__name__}"
    raise RuntimeError(last)


def scrape_bizinfo():
    out = {"items": [], "meta": {"keywords": KEYWORDS}}
    # 세션 쿠키 먼저 받기
    try:
        S.get("https://www.bizinfo.go.kr/", timeout=30)
        S.get(BIZINFO_LIST, timeout=30)
    except Exception:
        pass
    import time
    seen, errors, failed = {}, [], []
    for n, kw in enumerate(KEYWORDS):
        if n:
            time.sleep(1.5)  # 연달아 요청하면 기업마당이 거절하는 경우가 있어 간격을 둠
        slug = re.sub(r"\W+", "_", kw)
        for page in (1, 2, 3):
            try:
                r = bizinfo_fetch(kw, page, slug)
            except Exception as e:
                if page == 1:
                    errors.append(f"{kw}: {e}")
                    failed.append(kw)
                break
            url = r.url
            rows = [x for x in parse_tables(BeautifulSoup(r.text, "html.parser"), url) if x.get("title")]
            for x in rows:
                link = x["_link"] or url
                m = re.search(r"pblancId=([A-Z_0-9]+)", link + " " + (x.get("_js") or ""))
                key = m.group(1) if m else x["title"]
                if key in seen:
                    if kw not in seen[key]["keywords"]:
                        seen[key]["keywords"].append(kw)
                    continue
                period = x.get("period", "")
                seen[key] = {
                    "id": key,
                    "title": x["title"],
                    "type": x.get("type", ""),
                    "org": x.get("org", ""),
                    "period": period,
                    "start": start_of(period),
                    "deadline": deadline_of(period),
                    "date": (dates_in(x.get("date", "")) or [""])[0],
                    "keywords": [kw],
                    "link": (
                        f"https://www.bizinfo.go.kr/sii/siia/selectSIIA200Detail.do?pblancId={key}"
                        if m else link
                    ),
                }
            if len(rows) < 15:
                break
    if errors and len(errors) == len(KEYWORDS):
        raise RuntimeError("전 키워드 실패 - " + errors[0])
    out["items"] = list(seen.values())
    if errors:
        out["meta"]["partial_errors"] = errors
        out["meta"]["failed_keywords"] = failed
    return out


def scrape_bizinfo_api(key):
    """기업마당 공식 API (선택). BIZINFO_KEY 시크릿이 있으면 이걸 먼저 시도."""
    r = get(BIZINFO_API, params={"crtfcKey": key, "dataType": "json", "searchCnt": 1000})
    data = r.json()
    raw = data.get("jsonArray") or data.get("items") or []
    items = []
    for it in raw:
        title = it.get("pblancNm", "")
        kws = [k for k in KEYWORDS if k.replace(" ", "") in title.replace(" ", "")]
        if not kws:
            continue
        period = it.get("reqstBeginEndDe", "")
        items.append(
            {
                "id": it.get("pblancId"),
                "title": title,
                "type": it.get("pldirSportRealmLclasCodeNm", ""),
                "org": " / ".join(filter(None, [it.get("jrsdInsttNm"), it.get("excInsttNm")])),
                "period": period,
                "start": start_of(period),
                "deadline": deadline_of(period),
                "date": (dates_in(it.get("creatPnttm", "")) or [""])[0],
                "keywords": kws,
                "link": urljoin("https://www.bizinfo.go.kr", it.get("pblancUrl", "")),
            }
        )
    return {"items": items, "meta": {"keywords": KEYWORDS, "via": "api"}}


def scrape_bizinfo_history(prev_hist):
    """캘린더 '예상' 표시용: 같은 키워드로 마감된 공고까지 포함해 최근 13개월치 접수 일정을 모음.
    하루 한 번만 새로 받음."""
    import time
    today = now_kst().date()
    if prev_hist and (prev_hist.get("updated") or "")[:10] == today.isoformat() and prev_hist.get("keywords") == KEYWORDS:
        return prev_hist
    since = (today - timedelta(days=400)).isoformat()
    items, errors = {}, []
    for n, kw in enumerate(KEYWORDS):
        if n:
            time.sleep(1.5)
        slug = re.sub(r"\W+", "_", kw)
        for page in range(1, 6):
            try:
                r = bizinfo_fetch(kw, page, slug, end_at="")
            except Exception as e:
                errors.append(f"{kw}: {e}")
                break
            rows = [x for x in parse_tables(BeautifulSoup(r.text, "html.parser"), r.url) if x.get("title")]
            old = 0
            for x in rows:
                period = x.get("period", "")
                start, end = start_of(period), deadline_of(period)
                if not start:
                    continue
                if start < since:
                    old += 1
                    continue
                m = re.search(r"pblancId=([A-Z_0-9]+)", (x.get("_link") or "") + " " + (x.get("_js") or ""))
                key = m.group(1) if m else x["title"]
                it = items.setdefault(key, {
                    "id": key, "title": x["title"], "start": start, "deadline": end, "keywords": [],
                    "link": f"https://www.bizinfo.go.kr/sii/siia/selectSIIA200Detail.do?pblancId={key}" if m else BIZINFO_LIST,
                })
                if kw not in it["keywords"]:
                    it["keywords"].append(kw)
            if len(rows) < 15 or old == len(rows):
                break
            time.sleep(0.8)
    if errors and not items and prev_hist:
        return prev_hist
    return {"updated": now_kst().isoformat(timespec="minutes"), "keywords": KEYWORDS,
            "items": sorted(items.values(), key=lambda i: i["start"]), "errors": errors}


# ───────── 4. K-Startup (기업마당 탭에 합침) ─────────
KS_LIST = "https://www.k-startup.go.kr/web/contents/bizpbanc-ongoing.do"
KS_VIEW = KS_LIST + "?schM=view&pbancSn={sn}"


def scrape_kstartup():
    """진행 중 공고 전체. 항목마다 go_view(번호) 링크가 있음."""
    items, seen = [], set()
    for page in range(1, 21):
        url = KS_LIST + (f"?page={page}" if page > 1 else "")
        r = get(url, headers={"Referer": KS_LIST})
        if page <= 2:
            save_debug(f"kstartup_p{page}", r.text)
        soup = BeautifulSoup(r.text, "html.parser")
        new = 0
        for a in soup.find_all(lambda t: t.name == "a" and re.search(r"go_view\(", (t.get("href") or "") + (t.get("onclick") or ""))):
            m = re.search(r"go_view\(\s*'?(\d+)", (a.get("href") or "") + (a.get("onclick") or ""))
            if not m or m.group(1) in seen:
                continue
            sn = m.group(1)
            seen.add(sn)
            new += 1
            box = a.find_parent("li") or a.parent
            tit = box.select_one(".tit") or a
            title = clean(tit.get_text(" "))
            text = clean(box.get_text(" "))
            def after(label):
                mm = re.search(label + r"\s*:?\s*(20\d{2}[-.]\d{1,2}[-.]\d{1,2})", text)
                return dates_in(mm.group(1))[0] if mm else None
            start, end, reg = after("시작일자"), after("마감일자"), after("등록일자")
            flags = [clean(x.get_text()) for x in box.select("[class*=flag]") if clean(x.get_text())]
            flags = [f for f in flags if not re.match(r"D-|새로운", f)]
            org = ""
            for sp in box.select(".list, .bottom span"):
                t = clean(sp.get_text(" "))
                if t and not re.search(r"일자|조회|20\d{2}-", t):
                    org = t
                    break
            items.append({
                "id": "KS_" + sn,
                "title": title,
                "type": " / ".join(flags[:2]),
                "org": org,
                "period": f"{start or ''} ~ {end or ''}" if (start or end) else "",
                "start": start,
                "deadline": end,
                "date": reg or "",
                "keywords": [],
                "link": KS_VIEW.format(sn=sn),
            })
        if new == 0:
            break
    return items


TITLE_NOISE = re.compile(r"[\s\[\]()（）「」『』<>〈〉【】\"'“”‘’·ㆍ,._\-~:]|공고|모집|안내|20\d{2}년?|\d+차")


def title_key(t):
    return TITLE_NOISE.sub("", t or "").lower()


def same_notice(a, b):
    from difflib import SequenceMatcher
    ka, kb = title_key(a["title"]), title_key(b["title"])
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    short, long_ = sorted((ka, kb), key=len)
    if len(short) >= 12 and short in long_:
        return True
    if SequenceMatcher(None, ka, kb).ratio() >= 0.88:
        # 마감일이 둘 다 있으면 같아야 같은 공고로 봄
        return not (a.get("deadline") and b.get("deadline") and a["deadline"] != b["deadline"])
    return False


def scrape_biz_combined(biz_key=None, prev_items=None):
    """기업마당 키워드 결과 + K-Startup 진행 공고. 같은 공고는 하나로 합침."""
    prev_items = prev_items or []
    meta, errors = {"keywords": KEYWORDS}, []
    try:
        biz = (scrape_bizinfo_api(biz_key) if biz_key else scrape_bizinfo())
        meta.update({k: v for k, v in biz.get("meta", {}).items() if k != "keywords"})
        errors.extend(biz.get("meta", {}).get("partial_errors") or [])
        biz_items = biz["items"]
    except Exception as e:
        traceback.print_exc()
        errors.append(f"기업마당: {type(e).__name__}")
        biz_items = [dict(it, links=None) for it in prev_items if "bizinfo" in it.get("sites", ["bizinfo"])]
    try:
        ks_all = scrape_kstartup()
        if not ks_all:
            errors.append("K-Startup: 0건 (debug/ 확인)")
        ks_items = []
        for ks in ks_all:  # 기업마당과 같은 키워드로 거름
            hit = [k for k in KEYWORDS if k.replace(" ", "").lower() in ks["title"].replace(" ", "").lower()]
            if hit:
                ks["keywords"] = hit
                ks_items.append(ks)
        meta["kstartup_total"] = len(ks_all)
    except Exception as e:
        traceback.print_exc()
        errors.append(f"K-Startup: {type(e).__name__}: {e}")
        ks_items = []

    # 이번에 실패한 키워드의 공고는 직전 수집분을 그대로 유지 (사라졌다가 NEW로 다시 뜨는 것 방지)
    failed = set(meta.get("failed_keywords") or [])
    if failed:
        have = {it["id"] for it in biz_items}
        for old in prev_items:
            if "bizinfo" not in (old.get("sites") or ["bizinfo"]) or old.get("id") in have:
                continue
            if failed & set(old.get("keywords") or []):
                biz_items.append({k: v for k, v in old.items() if k not in ("sites", "links", "alt_ids", "first_seen")}
                                 | {"link": (old.get("links") or {}).get("bizinfo") or old.get("link")})
                have.add(old["id"])
    out = []
    for it in biz_items:
        it = {k: v for k, v in it.items() if k not in ("links", "sites", "alt_ids")}
        it["sites"] = ["bizinfo"]
        it["links"] = {"bizinfo": it["link"]}
        out.append(it)
    merged = 0
    for ks in ks_items:
        hit = next((b for b in out if "kstartup" not in b["sites"] and same_notice(b, ks)), None)
        if hit:
            hit["sites"].append("kstartup")
            hit["links"]["kstartup"] = ks["link"]
            hit.setdefault("alt_ids", []).append(ks["id"])
            hit["org"] = hit.get("org") or ks["org"]
            hit["keywords"] = list(dict.fromkeys((hit.get("keywords") or []) + ks["keywords"]))
            merged += 1
        else:
            ks["sites"] = ["kstartup"]
            ks["links"] = {"kstartup": ks["link"]}
            out.append(ks)
    meta["merged"] = merged
    meta["counts"] = {"bizinfo": len(biz_items), "kstartup": len(ks_items)}
    if errors:
        meta["partial_errors"] = errors
    if not out and errors:
        raise RuntimeError(" / ".join(errors))
    return {"items": out, "meta": meta}


# ───────── 5. 혁신바우처 (mssmiv) ─────────
MSS_LIST = "https://www.mssmiv.com/portal/board/BoardList?bbsId=1"


def mss_is_queue(html):
    return "ft_queue" in html or "waitTimer" in html


def mss_wait_queue(sess, max_wait=240):
    """사이트 대기열 스크립트(ft_queue.v2.js)와 같은 순서로 차례를 기다림.
    getTicketStatus를 서버가 정한 간격(refreshRate)으로 확인 -> canAccess면 입장 쿠키 확인."""
    import time
    base = "https://www.mssmiv.com"
    hdr = {"Referer": MSS_LIST, "Accept": "application/json"}
    log, t0 = [], time.time()
    while time.time() - t0 < max_wait:
        r = sess.get(base + "/_queue/getTicketStatus", headers=hdr, timeout=30)
        if r.status_code == 503:
            wait = min(60, max(10, int(r.headers.get("Retry-After") or 30)))
            log.append(f"503 대기 {wait}s")
            time.sleep(wait)
            continue
        r.raise_for_status()
        d = r.json()
        log.append({k: d.get(k) for k in ("canAccess", "ticketAheadCnt", "refreshRate", "accessUrl")})
        if d.get("canAccess"):
            c = sess.get(base + "/_queue/checkAdmissionCookie", headers=hdr, timeout=30)
            ok = c.ok and c.json().get("ready") is True
            log.append({"admission": ok})
            (DEBUG / "mssmiv_probe.json").write_text(json.dumps(log, ensure_ascii=False, indent=1), encoding="utf-8")
            return ok
        time.sleep(max(1, float(d.get("refreshRate") or 10)))
    (DEBUG / "mssmiv_probe.json").write_text(json.dumps(log, ensure_ascii=False, indent=1), encoding="utf-8")
    return False


MSS_BASE = "https://www.mssmiv.com"
MSS_VIEW = MSS_BASE + "/portal/board/BoardView?bbs_id=1&ntt_id={id}"


def mss_rows(html, seen, out):
    soup = BeautifulSoup(html, "html.parser")
    for x in parse_tables(soup, MSS_LIST):
        t = x.get("title")
        m = re.search(r"goDetail\(\s*'?(\d+)", x.get("_js") or "")
        if not t or not m or m.group(1) in seen:
            continue
        nid = m.group(1)
        seen.add(nid)
        period = x.get("period", "")
        out.append({
            "id": "MS_" + nid,
            "ntt": nid,
            "title": t,
            "type": x.get("type", ""),
            "date": (dates_in(x.get("date", "")) or [""])[0],
            "period": period,
            "deadline": deadline_of(period) if period else None,
            "notice": not (x.get("no") or "").strip().isdigit(),
            "link": MSS_VIEW.format(id=nid),
        })


def scrape_mssmiv():
    out = {"items": [], "meta": {}}
    sess = requests.Session()
    sess.headers.update(HEADERS)
    r = sess.get(MSS_LIST, timeout=30)
    html = r.text
    if mss_is_queue(html):
        if not mss_wait_queue(sess):
            raise RuntimeError("접속 대기열 통과 못함 (debug/mssmiv_probe.json)")
        r = sess.get(MSS_LIST, timeout=30, headers={"Referer": MSS_LIST})
        html = r.text
        if mss_is_queue(html):
            raise RuntimeError("입장 후에도 대기열 화면 (debug/mssmiv_list.html)")
    save_debug("mssmiv_list", html)
    seen, items = set(), []
    mss_rows(html, seen, items)
    # 2~3페이지: 사이트와 같은 방식(POST 폼)으로 요청
    for page in (2, 3):
        try:
            r = sess.post(MSS_BASE + "/portal/board/BoardList", timeout=30, headers={"Referer": MSS_LIST},
                          data={"activeMenuCd": "EZ009001000", "pageNo": page, "bbs_id": "1", "ntt_id": "",
                                "suprtBusiMstSeq": "", "search_text": "", "start_date": "", "end_date": ""})
            before = len(items)
            mss_rows(r.text, seen, items)
            if len(items) == before:
                break
        except Exception:
            break
    # 상세 주소(GET)가 바로 열리는지 확인. 안 되면 화면에서 POST 도우미 페이지로 연결
    get_ok = False
    sample = next((i for i in items if not i["notice"]), items[0] if items else None)
    if sample:
        try:
            v = sess.get(sample["link"], timeout=30, headers={"Referer": MSS_LIST})
            save_debug("mssmiv_view_get", v.text)
            get_ok = v.ok and not mss_is_queue(v.text) and title_key(sample["title"])[:12] in title_key(BeautifulSoup(v.text, "html.parser").get_text(" "))
        except Exception:
            pass
    out["meta"]["get_ok"] = get_ok
    out["items"] = items
    return out


# ───────── 실행 ─────────
def main():
    prev = {}
    if DATA.exists():
        try:
            prev = json.loads(DATA.read_text(encoding="utf-8"))
        except Exception:
            prev = {}

    biz_key = os.environ.get("BIZINFO_KEY")
    prev_biz = prev.get("sources", {}).get("bizinfo", {}).get("items", [])
    jobs = {
        "ripc": scrape_ripc,
        "export": scrape_export,
        "bizinfo": lambda: scrape_biz_combined(biz_key, prev_biz),
        "mssmiv": scrape_mssmiv,
    }

    result = {"updated": now_kst().isoformat(timespec="minutes"), "sources": {}}
    today = now_kst().strftime("%Y-%m-%d")

    for name, fn in jobs.items():
        src = {"ok": False, "error": None, "items": [], "meta": {}}
        try:
            got = fn()
            src.update(got)
            src["ok"] = True
            if not got["items"]:
                src["error"] = "목록 0건 (구조 변경 또는 차단 가능성, debug/ 확인)"
            elif got.get("meta", {}).get("partial_errors"):
                src["error"] = f"일부 페이지 수집 실패 ({len(got['meta']['partial_errors'])}건), 다음 수집 때 다시 시도"
        except Exception as e:
            src["error"] = f"{type(e).__name__}: {e}"
            traceback.print_exc()
            # 실패 시 직전 데이터 유지
            old = prev.get("sources", {}).get(name, {})
            src["items"] = old.get("items", [])
            src["meta"] = old.get("meta", {})
            src["stale"] = True

        # 신규 표시용 first_seen 유지
        prev_src = prev.get("sources", {}).get(name, {})
        old_seen = {}
        for it in prev_src.get("items", []):
            for i in [it.get("id")] + (it.get("alt_ids") or []):
                old_seen[i] = it.get("first_seen")
        had_ks = any("kstartup" in (it.get("sites") or []) for it in prev_src.get("items", []))
        # baseline: 첫 수집일. 이 날까지 들어온 공고는 NEW로 치지 않음
        baseline = prev_src.get("baseline")
        if not baseline:
            firsts = [v for v in old_seen.values() if v]
            baseline = min(firsts) if firsts else today
        src["baseline"] = baseline
        for it in src["items"]:
            ids = [it.get("id")] + (it.get("alt_ids") or [])
            known = next((old_seen[i] for i in ids if old_seen.get(i)), None)
            if not known and name == "bizinfo" and not had_ks and it.get("sites") == ["kstartup"]:
                known = baseline  # K-Startup 첫 수집분은 NEW 제외
            it["first_seen"] = known or it.get("first_seen") or today

        print(f"[{name}] ok={src['ok']} items={len(src['items'])} err={src['error']}")
        result["sources"][name] = src

    # 캘린더용 과거 일정 (실패해도 직전 것 유지)
    try:
        result["history"] = scrape_bizinfo_history(prev.get("history"))
        print(f"[history] items={len(result['history']['items'])} err={result['history'].get('errors')}")
    except Exception:
        traceback.print_exc()
        if prev.get("history"):
            result["history"] = prev["history"]

    DATA.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
