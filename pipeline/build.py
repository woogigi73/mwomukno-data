"""매일 새벽 실행되는 데이터 갱신 작업.

1) 지역(시·군·구) 목록을 확인한다 (처음 한 번, 이후 90일마다).
2) 오래된 지역부터 일반음식점·휴게음식점(영업 중)을 받아 지역 파일을 만든다.
   하루 호출 한도 안에서 나눠 처리하므로 전국이 약 1주일 주기로 갱신된다.
3) 부산 지역은 모범음식점 표시를 붙인다.
4) 카카오 장소 ID를 매칭한다(부산 우선, 하루 한도 안에서).
5) docs/v1/ 아래에 앱이 받을 파일과 목록(manifest.json)을 쓴다.

어떤 단계가 실패해도 이미 배포된 파일은 망가뜨리지 않는다.
"""
import datetime as dt
import hashlib
import json
import math
import os
import pathlib
import re
import time
from concurrent.futures import ThreadPoolExecutor

from . import blog, sources
from .classify import clean_text, classify, name_similarity, norm_name
from .geo import distance_m, legacy_fix, tm5174_to_wgs84
from .safehttp import HttpError, get_json, log, redact, secret

ROOT = pathlib.Path(".")
STATE = ROOT / "state"
OUT = ROOT / "docs" / "v1"
REGION_DIR = OUT / "r"
REPORT = ROOT / "reports" / "last_run.md"

KST = dt.timezone(dt.timedelta(hours=9))
NOW = dt.datetime.now(KST)
TODAY = NOW.strftime("%Y%m%d")

BUDGET = {
    "general": int(os.environ.get("BUDGET_GENERAL", "8500")),
    "rest": int(os.environ.get("BUDGET_REST", "8500")),
    "model": int(os.environ.get("BUDGET_MODEL", "900")),
    "kakao": int(os.environ.get("BUDGET_KAKAO", "60000")),
    "blog": int(os.environ.get("BUDGET_BLOG", "29500")),  # 카카오 블로그 검색 하루 한도(약 3만) 안에서
}
TIME_LIMIT_S = int(os.environ.get("TIME_LIMIT_S", str(5 * 3600)))
REFRESH_DAYS = 6
DISCOVERY_DAYS = 90
BUSAN = range(3250000, 3410000)

used = {k: 0 for k in BUDGET}
USAGE_PATH = pathlib.Path("state") / "usage.json"
MAX_DISCOVERY_PER_RUN = int(os.environ.get("MAX_DISCOVERY_PER_RUN", "300"))
MAX_FINE_PER_RUN = int(os.environ.get("MAX_FINE_PER_RUN", "1000"))
MAX_FINE_SECONDS = 900      # 한 번 실행에서 빠진 지역 찾기에 쓰는 시간(나머지는 카카오·블로그 몫)
KAKAO_RETRY_DAYS = 60       # 카카오에서 못 찾은 가게를 다시 찾아보는 간격
KAKAO_RETRY_PER_RUN = int(os.environ.get("KAKAO_RETRY_PER_RUN", "5000"))  # 한 번에 너무 많이 하면 블로그 분석 시간이 없어진다
MODEL_OK: set = set()
MODEL_STATE = {"fail": ""}
HAS_MODEL_KEY = bool(os.environ.get("DATA_GO_MODEL_KEY", "").strip())
BUSAN_SEED = [str(c) for c in range(3250000, 3410000, 10000)]
report: list[str] = []
started = time.monotonic()


def note(msg: str) -> None:
    report.append(redact(msg))
    log(msg)


def time_left() -> float:
    return TIME_LIMIT_S - (time.monotonic() - started)


def load(path: pathlib.Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except json.JSONDecodeError:
        note(f"⚠️ {path} 파일이 손상되어 새로 만듭니다.")
        return default


def save(path: pathlib.Path, data, compact_lines: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    if compact_lines and isinstance(data, dict) and "r" in data:
        head = {k: v for k, v in data.items() if k != "r"}
        rows = ",\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in data["r"])
        text = json.dumps(head, ensure_ascii=False, separators=(",", ":"))[:-1] + ',"r":[\n' + rows + "\n]}\n"
    else:
        text = json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


# ---------------------------------------------------------------- 공공데이터 호출

def _items(payload) -> tuple[int, list, str, str]:
    resp = payload.get("response", {}) if isinstance(payload, dict) else {}
    header, body = resp.get("header", {}) or {}, resp.get("body", {}) or {}
    raw = body.get("items")
    if isinstance(raw, dict):
        raw = raw.get("item")
    if isinstance(raw, dict):
        raw = [raw]
    return int(body.get("totalCount") or 0), list(raw or []), str(header.get("resultCode", "")), \
        str(header.get("resultMsg", ""))


def fetch_all(api: str, url: str, key: str, cond: dict, page_size: int) -> list | None:
    """조건에 맞는 전체 목록. 한도가 부족하거나 오류면 None."""
    params = {"serviceKey": key, "pageNo": "1", "numOfRows": str(page_size), "returnType": "json", **cond}
    if used[api] >= BUDGET[api]:
        return None
    used[api] += 1
    _, payload = get_json(url, params, pause=0.05)
    total, items, code, msg = _items(payload)
    if code not in ("0", "00", ""):
        raise HttpError(200, f"결과코드 {code} {msg}")
    pages = math.ceil(total / page_size) if total else 1
    if used[api] + pages - 1 > BUDGET[api]:
        note(f"  · {api} 오늘 한도 부족으로 다음 실행에 처리 (필요 {pages}장)")
        used[api] -= 1
        return None
    def one(page):
        _, payload = get_json(url, {**params, "pageNo": str(page)}, pause=0.05)
        _, more, code, msg = _items(payload)
        if code not in ("0", "00", ""):
            raise HttpError(200, f"결과코드 {code} {msg}")
        return more

    rest_pages = list(range(2, pages + 1))
    with ThreadPoolExecutor(max_workers=3) as pool:  # 응답이 느린 날에도 밀리지 않게 3쪽씩 동시에
        for i in range(0, len(rest_pages), 12):
            if time_left() < 300:
                return None
            chunk = rest_pages[i:i + 12]
            used[api] += len(chunk)
            for more in pool.map(one, chunk):  # 순서 그대로 이어 붙인다
                items.extend(more)
    if len(items) < total:
        note(f"  · {api} 건수 불일치 (기대 {total}, 받음 {len(items)}) — 이번 결과는 쓰지 않음")
        return None
    return items


def probe_total(api: str, url: str, key: str, cond: dict) -> tuple[int, dict | None]:
    used[api] += 1
    _, payload = get_json(url, {"serviceKey": key, "pageNo": "1", "numOfRows": "1", "returnType": "json", **cond},
                          retries=3, pause=0.05)
    total, items, code, msg = _items(payload)
    if code not in ("0", "00", ""):
        raise HttpError(200, f"결과코드 {code} {msg}")
    return total, (items[0] if items else None)


# ---------------------------------------------------------------- 지역

def region_name(addr: str) -> str:
    t = clean_text(addr, 80).split(" ")
    if len(t) >= 3 and t[1].endswith("시") and t[2].endswith("구"):
        return " ".join(t[:3])
    return " ".join(t[:2])


def discover_regions(regions: dict, key: str) -> None:
    last = regions.get("_meta", {}).get("discovered", "")
    if last and (NOW - dt.datetime.strptime(last, "%Y%m%d").replace(tzinfo=KST)).days < DISCOVERY_DAYS:
        return
    note("지역 코드 확인 (나눠서 진행)")
    found = 0
    errors = 0
    checked = 0
    candidates = list(range(3000000, 7000000, 5000))
    for code in candidates:
        cursor0 = regions.get("_meta", {}).get("cursor", 0)
        if code >= cursor0 and checked >= MAX_DISCOVERY_PER_RUN:
            note(f"  · 지역 확인 {code}부터 다음 실행에서 이어 합니다.")
            regions.setdefault("_meta", {})["cursor"] = code
            return
        if used["general"] >= BUDGET["general"] - 50 or time_left() < 600:
            note("  · 지역 확인을 다음 실행에서 이어 합니다.")
            regions.setdefault("_meta", {})["cursor"] = code
            return
        cursor = regions.get("_meta", {}).get("cursor", 0)
        if code < cursor:
            continue
        checked += 1
        try:
            total, item = probe_total("general", sources.GENERAL, key,
                                      {"cond[OPN_ATMY_GRP_CD::EQ]": str(code), "cond[SALS_STTS_CD::EQ]": "01"})
        except HttpError as e:
            errors += 1
            if errors <= 3:
                note(f"  · 코드 {code} 확인 실패: {e} {e.body[:150]}")
            if errors >= 8 and found == 0 and checked <= 10:
                note("⚠️ 공공데이터 호출이 계속 실패해 지역 확인을 멈춥니다 (키·활용신청 확인 필요).")
                return
            continue
        if total and item:
            name = region_name(item.get("ROAD_NM_ADDR") or item.get("LOTNO_ADDR") or "")
            entry = regions.setdefault(str(code), {"last": "00000000"})
            entry.update({"name": name, "estimate": total})
            found += 1
    known = sum(1 for c in regions if not c.startswith("_"))
    if known < 100:
        note(f"⚠️ 지역을 {known}곳만 찾았습니다. 키/주소 문제일 수 있어 다음 실행에 다시 확인합니다.")
        regions.setdefault("_meta", {})["cursor"] = 0
        return
    regions.setdefault("_meta", {}).update({"discovered": TODAY, "cursor": 0})
    note(f"  · 지역 {found}곳 확인")


# 특별자치도 전환·구 개편으로 새로 받은 코드는 5,000 단위가 아니다(예: 4181000 꼴). 위 확인에서 통째로 빠졌던
# 강원·전북·인천 일부·군위를 찾으려고 500 단위로 한 번 더 훑는다. 빠졌을 가능성이 큰 구간부터.
# 순서: 강원 → 전북 → 군위·인천 → 전국. 찾은 코드가 대부분 1,000 단위라 1,000 단위를 먼저 본다.
FINE_FIRST = ((4170000, 4380000), (4630000, 4800000), (5130000, 5160000), (3480000, 3600000), (6470000, 6560000))
FINE_VERSION = 2  # 확인 순서를 바꾸면 올린다(처음부터 다시)


def fine_candidates() -> list:
    order = [c for a, b in FINE_FIRST for c in range(a, b, 1000)]
    order += [c for a, b in FINE_FIRST for c in range(a, b, 500)]
    order += list(range(3000000, 7000000, 1000)) + list(range(3000000, 7000000, 500))
    return [c for c in dict.fromkeys(order) if c % 5000]  # 5,000 단위는 discover_regions가 확인한다


def fine_pending(regions: dict) -> bool:
    last = regions.get("_meta", {}).get("fine_done", "")
    return not last or (NOW - dt.datetime.strptime(last, "%Y%m%d").replace(tzinfo=KST)).days >= DISCOVERY_DAYS


def discover_fine(regions: dict, key: str) -> int:
    """촘촘한 지역 코드 확인을 이어서 진행(3개씩 동시에). 반환: 이번에 새로 찾은 지역 수."""
    if not fine_pending(regions):
        return 0
    meta = regions.setdefault("_meta", {})
    if meta.get("fine_v") != FINE_VERSION:
        meta.update({"fine_v": FINE_VERSION, "fine_pos": 0, "fine_fail": []})
    todo = fine_candidates()
    pos = int(meta.get("fine_pos", 0))
    failed = [int(c) for c in meta.get("fine_fail", [])]
    found = checked = 0
    began = time.monotonic()

    def ask(code):
        if str(code) in regions:
            return code, 0, None, None
        try:
            total, item = probe_total("general", sources.GENERAL, key,
                                      {"cond[OPN_ATMY_GRP_CD::EQ]": str(code), "cond[SALS_STTS_CD::EQ]": "01"})
            return code, total, item, None
        except HttpError as e:
            return code, 0, None, e

    with ThreadPoolExecutor(max_workers=3) as pool:
        while pos < len(todo) or failed:
            if checked >= MAX_FINE_PER_RUN or used["general"] >= BUDGET["general"] - 1500 \
                    or time_left() < 1200 or time.monotonic() - began > MAX_FINE_SECONDS:
                break  # 남은 호출·시간은 정기 갱신 몫
            retry = pos >= len(todo)
            size = min(25, MAX_FINE_PER_RUN - checked)
            chunk = failed[:size] if retry else todo[pos:pos + size]
            results = list(pool.map(ask, chunk))
            errs = [r for r in results if r[3] is not None]
            if len(errs) == len(results) and (len(results) > 3 or not retry):  # 서버가 멈춘 것 같으면 자리를 옮기지 않고 다음 실행에
                note(f"  · 지역 추가 확인을 잠시 멈춥니다: {errs[0][3]}")
                break
            checked += len(chunk)
            if retry:
                failed = failed[size:]
            else:
                pos += len(chunk)
                failed += [r[0] for r in errs]  # 마지막에 한 번 더 확인
            for code, total, item, _ in results:
                if total and item:
                    regions[str(code)] = {"last": "00000000", "estimate": total,
                                          "name": region_name(item.get("ROAD_NM_ADDR") or item.get("LOTNO_ADDR") or "")}
                    found += 1
                    note(f"  · 새 지역 {code} {regions[str(code)]['name']} ({total}곳)")
    meta["fine_pos"], meta["fine_fail"] = pos, failed
    if pos >= len(todo) and not failed:
        meta.update({"fine_done": TODAY, "fine_pos": 0})
    note(f"- 빠진 지역 찾기: {checked}개 코드 확인, 새 지역 {found}곳 (진행 {min(pos, len(todo))}/{len(todo)})")
    return found


def area_name(rows: list, fallback: str = "") -> str:
    """파일에 든 가게 주소로 지역 이름을 정한다. 구가 여럿이면 시 이름만(창원시 진해구 → 창원시)."""
    cnt: dict = {}
    for r in rows:
        n = region_name(r[6])
        if n:
            cnt[n] = cnt.get(n, 0) + 1
    if not cnt:
        return fallback
    top = max(cnt, key=lambda k: (cnt[k], k))
    if top.startswith("세종"):
        return "세종특별자치시"
    parts = top.split(" ")
    if len(parts) == 3:  # '경상남도 창원시 진해구'
        city = " ".join(parts[:2])
        if cnt[top] < 0.9 * sum(v for k, v in cnt.items() if k == city or k.startswith(city + " ")):
            return city
    return top


# ---------------------------------------------------------------- 레코드 변환

def to_record(item: dict, source: str) -> list | None:
    status = str(item.get("SALS_STTS_CD", "")).strip()
    if status and status != "01":
        return None
    name = clean_text(item.get("BPLC_NM"), 40)
    if not name:
        return None
    uptae = item.get("BZSTAT_SE_NM") or item.get("SNTTN_BZSTAT_NM") or item.get("UPTAE_NM") or ""
    kind, label = classify(uptae, name, source)
    if not kind:
        return None
    pos = tm5174_to_wgs84(item.get("CRD_INFO_X"), item.get("CRD_INFO_Y"))
    addr = clean_text(item.get("ROAD_NM_ADDR") or item.get("LOTNO_ADDR"), 90)
    phone = "".join(ch for ch in str(item.get("TELNO") or item.get("SITE_TELNO") or "") if ch.isdigit() or ch == "-")[:14]
    opened = "".join(ch for ch in str(item.get("LCPMT_YMD") or "") if ch.isdigit())[:8]
    mng = clean_text(item.get("MNG_NO"), 40) or hashlib.sha1(f"{name}|{addr}".encode()).hexdigest()[:16]
    return {
        "id": ("g" if source == "general" else "r") + mng,
        "name": name, "kind": kind, "cat": label,
        "lat": round(pos[0], 6) if pos else None, "lng": round(pos[1], 6) if pos else None,
        "addr": addr, "tel": phone if len(phone) >= 9 else "",
        "open": int(opened) if len(opened) == 8 else 0,
    }


def load_model_busan(code: str, key: str) -> list:
    """부산 모범음식점(행정안전부 모범음식점정보). 실패하면 빈 목록."""
    if not key or int(code) not in BUSAN or used["model"] >= BUDGET["model"]:
        return []
    try:
        items = fetch_all("model", sources.MODEL, key, {"cond[OPN_ATMY_GRP_CD::EQ]": code,
                                                        "cond[SALS_STTS_CD::EQ]": "01"}, sources.PAGE_SIZE)
    except HttpError as e:
        note(f"  · 모범음식점 {code} 실패: {e}")
        MODEL_STATE["fail"] = TODAY
        return []
    MODEL_OK.add(code)
    out = []
    for it in items or []:
        if clean_text(it.get("DSGN_RTRCN_YMD"), 10):
            continue  # 지정 취소
        out.append({"name": clean_text(it.get("BSNSSP_NM") or it.get("BPLC_NM"), 40),
                    "addr": clean_text(it.get("ROAD_NM_ADDR") or it.get("LCTN_ADDR"), 90),
                    "food": clean_text(it.get("PRINC_FD_KND"), 20)})
    return out


def mark_model(records: list, models: list) -> int:
    if not models:
        return 0
    by_name: dict[str, list] = {}
    for r in records:
        by_name.setdefault(norm_name(r["name"]), []).append(r)
    hit = 0
    for m in models:
        cands = by_name.get(norm_name(m["name"]), [])
        if not cands:
            cands = [r for r in records if name_similarity(r["name"], m["name"]) >= 0.9]
        best = None
        for r in cands:
            if m["addr"] and r["addr"] and norm_name(m["addr"])[:12] == norm_name(r["addr"])[:12]:
                best = r
                break
            best = best or (r if len(cands) == 1 else None)
        if best:
            best["model"] = 1
            if m["food"]:
                best["food"] = m["food"]
            hit += 1
    return hit


# ---------------------------------------------------------------- 카카오

def kakao_retry(prev) -> bool:
    """예전에 카카오에서 못 찾았고 시간이 지나 다시 찾아볼 때가 됐는가."""
    return bool(prev) and not prev[0] and \
        (NOW - dt.datetime.strptime(prev[1], "%Y%m%d").replace(tzinfo=KST)).days >= KAKAO_RETRY_DAYS


def kakao_match(records: list, kakao_state: dict, key: str) -> int:
    matched = 0
    headers = {"Authorization": f"KakaoAK {key}"}
    for r in records:
        if used["kakao"] >= BUDGET["kakao"] or time_left() < 700:
            break
        prev = kakao_state.get(r["id"])
        if prev and not kakao_retry(prev):
            continue
        if r["lat"] is None:
            continue  # 공공데이터 좌표가 없는 곳은 카카오로 좌표를 채우지 않는다(카카오 정책상 좌표 저장 불가)
        params = {"query": r["name"], "size": "5",
                  "x": f"{r['lng']:.6f}", "y": f"{r['lat']:.6f}", "radius": "200", "sort": "distance"}
        used["kakao"] += 1
        try:
            _, data = get_json(sources.KAKAO_KEYWORD, params, headers=headers, retries=3, pause=0.02)
        except HttpError as e:
            if e.status in (401, 403):
                note(f"⚠️ 카카오 인증 오류(HTTP {e.status}) — 카카오 매칭을 멈춥니다.")
                BUDGET["kakao"] = 0
                break
            if e.status == 429:
                note("⚠️ 카카오 호출 한도 도달 — 내일 이어서 합니다.")
                BUDGET["kakao"] = 0
                break
            continue
        best, best_score = None, 0.0
        for d in (data.get("documents") or [])[:5]:
            if d.get("category_group_code") not in ("FD6", "CE7") and not str(d.get("category_name", "")).startswith(("음식점", "카페")):
                continue
            score = name_similarity(r["name"], d.get("place_name", ""))
            try:
                dx, dy = float(d.get("x")), float(d.get("y"))
            except (TypeError, ValueError):
                continue
            if distance_m(r["lat"], r["lng"], dy, dx) > 150:  # 같은 가게인지 확인하는 데만 쓰고 저장하지 않는다
                continue
            if score > best_score:
                best, best_score = d, score
        kid = ""
        if best is not None and best_score >= 0.6 and str(best.get("id", "")).isdigit():
            kid = str(best["id"])
            matched += 1
        kakao_state[r["id"]] = [kid, TODAY]  # 저장하는 건 카카오 장소 ID뿐(카카오 정책상 허용)
    return matched


# ---------------------------------------------------------------- 블로그 언급량·추천 메뉴

COLS = ["id", "name", "kind", "cat", "lat6", "lng6", "addr", "tel", "open", "flags", "kakao", "food", "blog", "menu", "hours", "eval"]
_CHAIN: dict = {}


def base_name(name: str) -> str:
    n = norm_name(name)
    return re.sub(r"[가-힣a-z0-9]{1,8}점$", "", n) if len(n) > 4 else n


_FIRST: dict = {}
_REGIONISH = re.compile(r"(시|구|군|동|읍|면|리|역|점)$")


def first_word(name: str) -> str:
    parts = (name or "").split()
    return norm_name(parts[0]) if len(parts) > 1 else ""


def chain_names() -> dict:
    """전국에서 같은 이름(지점명 뺀)이 5곳 이상이면 체인으로 본다.
    '굽네치킨 명지국제신도시'처럼 '점' 없이 지점 이름을 붙인 경우를 위해 첫 낱말도 센다."""
    if not _CHAIN:
        cnt: dict = {}
        first: dict = {}
        for path in REGION_DIR.glob("*.json"):
            for r in load(path, {}).get("r", []):
                b = base_name(r[1])
                cnt[b] = cnt.get(b, 0) + 1
                f = first_word(r[1])
                if f:
                    first[f] = first.get(f, 0) + 1
        _CHAIN.update({k: v for k, v in cnt.items() if v >= 5})
        _CHAIN.setdefault("", 0)
        _FIRST.update({k: v for k, v in first.items() if v >= 8 and len(k) >= 3 and not _REGIONISH.search(k)})
    return _CHAIN


def is_chain(name: str) -> bool:
    chain_names()
    return base_name(name) in _CHAIN or first_word(name) in _FIRST


def apply_blog(rows: list, bstate: dict) -> bool:
    """지역 파일 행에 블로그 단계(12)와 추천 메뉴(13)를 채운다. 바뀐 게 있으면 True."""
    changed = False
    for r in rows:
        while len(r) < len(COLS):
            r.append(-1 if len(r) == 12 else "")  # 12 blog, 13 menu, 14 hours, 15 eval
            changed = True
        v = bstate.get(r[0])
        b = int(v[0]) if v and len(v) >= 4 and v[3] == blog.VERSION else -1
        if b >= 0 and len(v) >= 9:  # 저장된 숫자로 다시 계산 (계산 방식이 바뀌어도 다시 검색할 필요 없음)
            try:
                b = blog.score_stats(r[1], *[int(x) for x in v[4:9]], is_chain(r[1]))
            except (TypeError, ValueError):
                pass
        menu = blog.merge_menu(r[11], (v[1].split("·") if v and v[1] else []), r[1], r[6], r[2])
        hours = v[9] if v and len(v) >= 10 and v[3] == blog.VERSION else ""
        ev = blog.review_eval(v[10:21], b) if v and len(v) >= 21 else ""
        if r[12] != b or r[13] != menu or r[14] != hours or r[15] != ev:
            r[12], r[13], r[14], r[15] = b, menu, hours, ev
            changed = True
    return changed


def blog_stale(v) -> bool:
    if not v or len(v) < 4 or v[3] != blog.VERSION:
        return True
    if len(v) < 21:
        return True  # 후기 분석(맛·친절·가성비…)이 없는 예전 결과 → 다시 확인 (그 전까지는 예전 결과를 그대로 씀)
    return (NOW - dt.datetime.strptime(v[2], "%Y%m%d").replace(tzinfo=KST)).days >= blog.REFRESH_DAYS


def blog_update(rows: list, bstate: dict, key: str) -> int:
    """카카오 매칭된 식당만(진짜 있는 가게) 블로그 검색. 6곳씩 동시에 물어 빠르게. 반환: 새로 확인한 수."""
    headers = {"Authorization": f"KakaoAK {key}"}
    chains = chain_names()
    today = NOW.date()
    todo = [r for r in rows if r[10] and blog_stale(bstate.get(r[0]))]
    n = 0

    def ask(r):
        try:
            _, data = get_json(blog.BLOG_URL, {"query": blog.query(r[1], r[6]), "size": "20", "sort": "accuracy"},
                               headers=headers, retries=3)
            return r, data, None
        except HttpError as e:
            return r, None, e

    with ThreadPoolExecutor(max_workers=6) as pool:
        for i in range(0, len(todo), 60):
            room = BUDGET["blog"] - used["blog"]
            if room <= 0 or time_left() < 420:
                break
            chunk = todo[i:i + min(60, room)]
            used["blog"] += len(chunk)
            stop = False
            for r, data, err in pool.map(ask, chunk):
                if err is not None:
                    if err.status in (401, 403):
                        if not stop:
                            note(f"⚠️ 블로그 검색 권한 오류(HTTP {err.status}) — 카카오 앱 설정에서 '다음 검색'이 꺼져 있을 수 있어요. 오늘은 멈춥니다.")
                        stop = True
                    elif err.status == 429 or "limit" in (err.body or "").lower():
                        if not stop:
                            note("⚠️ 블로그 검색 하루 한도 도달 — 내일 이어서 합니다.")
                        stop = True
                    continue
                b, menu, stats, hours, asp = blog.evaluate(r[1], r[6], data, today, is_chain(r[1]))
                bstate[r[0]] = [b, "·".join(menu), TODAY, blog.VERSION, *stats, hours, *asp]
                n += 1
            if stop:
                BUDGET["blog"] = 0
                MODEL_STATE["blog_stop"] = TODAY
                break
    return n


def blog_left(regions: dict) -> bool:
    for code in [c for c in regions if not c.startswith("_")]:
        path = REGION_DIR / f"{code}.json"
        if not path.exists():
            continue
        bstate = load(STATE / "blog" / f"{code}.json", {})
        if any(r[10] and blog_stale(bstate.get(r[0])) for r in load(path, {}).get("r", [])):
            return True
    return False


# ---------------------------------------------------------------- 카카오 정책 지키기
# 카카오 로컬 API 응답의 좌표·장소명·주소는 저장할 수 없다(실시간 호출로만 사용). 저장 가능한 건 장소 ID뿐.
# 예전에 잠깐 좌표를 저장했던 기록이 있으면 지우고, 그 지역은 공공데이터 좌표로 다시 만든다.

def purge_kakao_coords(regions: dict) -> int:
    fixed = 0
    for code in [c for c in regions if not c.startswith("_")]:
        kpath = STATE / "kakao" / f"{code}.json"
        if not kpath.exists():
            continue
        kstate = load(kpath, {})
        bad = [k for k, v in kstate.items() if isinstance(v, list) and len(v) > 2]
        if not bad:
            continue
        for k in bad:
            v = kstate[k]
            kstate[k] = [v[0] if v[0] else "", v[1]]
        save(kpath, kstate)
        regions[code]["last"] = "00000000"  # 이번 실행에서 공공데이터 좌표로 다시 만든다
        fixed += len(bad)
    return fixed


def finalize_region(code: str, data: dict, info: dict) -> None:
    rows = data.get("r", [])
    data["cols"] = COLS
    path = REGION_DIR / f"{code}.json"
    save(path, data, compact_lines=True)
    blob = path.read_bytes()
    if rows:
        lats = [x[4] for x in rows]
        lngs = [x[5] for x in rows]
        info["bbox"] = [min(lats), min(lngs), max(lats), max(lngs)]
    info.update({"sha": hashlib.sha256(blob).hexdigest(), "size": len(blob)})


# ---------------------------------------------------------------- 지역 처리

def build_region(code: str, info: dict, keys: dict) -> bool:
    general = fetch_all("general", sources.GENERAL, keys["general"],
                        {"cond[OPN_ATMY_GRP_CD::EQ]": code, "cond[SALS_STTS_CD::EQ]": "01"}, sources.PAGE_SIZE)
    if general is None:
        return False
    if general and not info.get("name"):
        info["name"] = region_name(general[0].get("ROAD_NM_ADDR") or general[0].get("LOTNO_ADDR") or "")
    rest = []
    if keys["rest"]:
        rest = fetch_all("rest", sources.REST, keys["rest"],
                         {"cond[OPN_ATMY_GRP_CD::EQ]": code, "cond[SALS_STTS_CD::EQ]": "01"}, sources.PAGE_SIZE)
        if rest is None:
            return False
    records, seen = [], set()
    for src, items in (("general", general), ("rest", rest)):
        for it in items:
            rec = to_record(it, src)
            if rec and rec["id"] not in seen:
                seen.add(rec["id"])
                records.append(rec)
    models = load_model_busan(code, keys["model"])
    mcount = mark_model(records, models)

    path = REGION_DIR / f"{code}.json"
    old = load(path, None)
    old_names = {x[0]: x[1] for x in (old or {}).get("r", []) if len(x) > 1}
    renamed = {r["id"] for r in records if r["id"] in old_names and name_changed(old_names[r["id"]], r["name"])}
    kstate = load(STATE / "kakao" / f"{code}.json", {})
    for i in renamed:
        kstate.pop(i, None)  # 저장은 아래에서 결과를 실제로 반영할 때 한다

    rows = []
    for r in records:
        if r["lat"] is None:
            continue
        kid = (kstate.get(r["id"]) or [""])[0]
        flags = 1 if r.get("model") else 0
        rows.append([r["id"], r["name"], r["kind"], r["cat"], int(round(r["lat"] * 1e6)), int(round(r["lng"] * 1e6)),
                     r["addr"], r["tel"], r["open"], flags, kid, r.get("food", ""), -1, "", "", ""])
    bstate = load(STATE / "blog" / f"{code}.json", {})
    for i in renamed:
        bstate.pop(i, None)
    apply_blog(rows, bstate)
    rows.sort(key=lambda x: x[0])
    info["geo"] = 2  # 새 좌표 변환으로 만든 파일
    if not rows:
        note(f"  · {code} 결과 0건 — 파일을 바꾸지 않음")
        if not records and not info.get("count"):
            info["empty"] = TODAY  # 정말 가게가 없는 코드만(시간 부족·오류로 못 받은 곳은 다음 실행에 다시)
        return False

    if old and len(old.get("r", [])) > 200 and len(rows) < 0.6 * len(old["r"]):
        note(f"  · {code} 건수가 급감({len(old['r'])}→{len(rows)}) — 안전을 위해 이번 결과는 반영하지 않음")
        return False
    if renamed:
        forget(code, renamed)
        note(f"  · {code} 상호가 바뀐 {len(renamed)}곳은 카카오·블로그를 새로 확인합니다")
    info["name"] = area_name(rows, info.get("name", ""))
    lats = [x[4] for x in rows]
    lngs = [x[5] for x in rows]
    data = {"v": 1, "c": code, "n": info.get("name", ""), "u": TODAY,
            "cols": COLS, "r": rows}
    save(path, data, compact_lines=True)
    blob = path.read_bytes()
    if code in MODEL_OK:
        info["model_ok"] = TODAY
    info.pop("empty", None)
    info.update({"last": TODAY, "count": len(rows), "bbox": [min(lats), min(lngs), max(lats), max(lngs)],
                 "sha": hashlib.sha256(blob).hexdigest(), "size": len(blob), "model": mcount})
    nopos = len(records) - len(rows)
    info["nopos"] = nopos  # 공공데이터에 좌표가 없어 지도에 못 올린 곳
    note(f"  · {code} {info.get('name','')}: {len(rows)}곳 (모범 {mcount}, 좌표 없음 {nopos})")
    return True


def write_manifest(regions: dict) -> None:
    items = []
    for code, info in sorted(regions.items()):
        if code.startswith("_") or not info.get("count"):
            continue
        items.append({"c": code, "n": info.get("name", ""), "u": info["last"], "cnt": info["count"],
                      "b": info["bbox"], "sha": info["sha"], "size": info["size"]})
    save(OUT / "manifest.json", {"v": 1, "generated": NOW.strftime("%Y-%m-%dT%H:%M:%S+09:00"),
                                 "regions": items, "minApp": 1})


def load_usage() -> None:
    u = load(USAGE_PATH, {})
    if u.get("date") == TODAY:
        for k in used:
            used[k] = int(u.get(k, 0))
        MODEL_STATE["fail"] = u.get("model_fail", "")
        if u.get("blog_stop") == TODAY:  # 오늘 블로그 검색 한도를 이미 다 썼으면 이번 실행에서도 건너뜀
            MODEL_STATE["blog_stop"] = TODAY
            BUDGET["blog"] = 0


def save_usage() -> None:
    save(USAGE_PATH, {"date": TODAY, "model_fail": MODEL_STATE["fail"], "blog_stop": MODEL_STATE.get("blog_stop", ""), **used})


def is_stale(info: dict) -> bool:
    if info.get("empty") and (NOW - dt.datetime.strptime(info["empty"], "%Y%m%d").replace(tzinfo=KST)).days < 30:
        return False
    last = info.get("last", "00000000")
    if (HAS_MODEL_KEY and MODEL_STATE["fail"] != TODAY and info.get("count") and not info.get("model_ok")
            and info.get("busan")):
        return True  # 모범음식점 표시를 아직 못 붙인 부산 지역은 다시 만든다
    return last == "00000000" or (NOW - dt.datetime.strptime(last, "%Y%m%d").replace(tzinfo=KST)).days >= REFRESH_DAYS


def sync_kakao(rows: list, kstate: dict) -> bool:
    """행의 카카오 ID를 기록과 맞춘다. 연결이 지워진 가게는 빈칸으로(옛 가게로 연결되지 않게)."""
    changed = False
    for r in rows:
        kid = (kstate.get(r[0]) or [""])[0]
        if r[10] != kid:
            r[10] = kid
            changed = True
    return changed


def name_changed(old: str, new: str) -> bool:
    """같은 허가번호인데 다른 가게가 됐는가(띄어쓰기·지점 표기 차이는 같은 가게로 본다)."""
    a, b = norm_name(old), norm_name(new)
    return bool(a and b) and a not in b and b not in a and name_similarity(old, new) < 0.6


def forget(code: str, ids: set) -> int:
    """이 가게들의 카카오 연결·블로그 결과를 지운다(다음 매칭에서 새 이름으로 다시 찾는다)."""
    n = 0
    for kind in ("kakao", "blog"):
        path = STATE / kind / f"{code}.json"
        st = load(path, {})
        hit = [i for i in ids if i in st]
        for i in hit:
            del st[i]
        if hit:
            save(path, st)
        n = max(n, len(hit))
    return n


def apply_reset(regions: dict) -> int:
    """state/reset_ids.json 에 적힌 가게(예전에 상호가 바뀌었는데 옛 연결이 남은 곳)를 한 번 정리하고 파일을 지운다."""
    path = STATE / "reset_ids.json"
    todo = load(path, {})
    n = 0
    for code, ids in todo.items():
        if code not in regions:
            continue
        n += forget(code, set(ids))
        rpath = REGION_DIR / f"{code}.json"
        data = load(rpath, {})
        if data.get("r"):
            kstate = load(STATE / "kakao" / f"{code}.json", {})
            changed = sync_kakao(data["r"], kstate)
            changed |= apply_blog(data["r"], load(STATE / "blog" / f"{code}.json", {}))
            if changed:
                finalize_region(code, data, regions[code])
    path.unlink(missing_ok=True)
    return n


def kakao_stage(regions: dict, key: str, checkpoint) -> int:
    """모든 지역의 카카오 장소 ID 찾기. 반환: 확인한 가게 수."""
    count = 0
    retried = 0
    order = sorted([c for c in regions if not c.startswith("_")], key=lambda c: (0 if int(c) in BUSAN else 1, c))
    # 전국의 '처음 찾는 가게'(새 지역·상호 변경)를 다 끝낸 뒤에 '예전에 못 찾은 가게'를 다시 찾는다
    for redo, code in [(False, c) for c in order] + [(True, c) for c in order]:
        path = REGION_DIR / f"{code}.json"
        if not path.exists() or used["kakao"] >= BUDGET["kakao"] or time_left() < 750:
            continue
        kpath = STATE / "kakao" / f"{code}.json"
        kstate = load(kpath, {})
        data = load(path, {})
        if redo:
            pending = [r for r in data.get("r", []) if kakao_retry(kstate.get(r[0]))][:max(0, KAKAO_RETRY_PER_RUN - retried)]
            retried += len(pending)
        else:
            pending = [r for r in data.get("r", []) if r[0] not in kstate]
        if not pending:
            continue
        recs = [{"id": r[0], "name": r[1], "lat": r[4] / 1e6, "lng": r[5] / 1e6, "addr": r[6]} for r in pending]
        n = kakao_match(recs, kstate, key)
        count += len(recs)
        save(kpath, kstate)
        if sync_kakao(data["r"], kstate):
            save(path, data, compact_lines=True)
            blob = path.read_bytes()
            regions[code].update({"sha": hashlib.sha256(blob).hexdigest(), "size": len(blob)})
            note(f"  · {code} 카카오 추가 매칭 {n}곳")
        checkpoint()
    return count


def kakao_left(regions: dict) -> bool:
    """카카오 매칭이 아직 안 됐거나 다시 찾아볼 식당이 남아 있는가(부산 우선 확인)."""
    for code in sorted([c for c in regions if not c.startswith("_")], key=lambda c: (0 if int(c) in BUSAN else 1, c)):
        path = REGION_DIR / f"{code}.json"
        if not path.exists():
            continue
        kstate = load(STATE / "kakao" / f"{code}.json", {})
        if any(r[0] not in kstate or kakao_retry(kstate[r[0]]) for r in load(path, {}).get("r", [])):
            return True
    return False


def main() -> None:
    keys = {
        "general": secret("DATA_GO_KR_KEY"),
        "rest": secret("DATA_GO_REST_KEY", required=False),
        "model": secret("DATA_GO_MODEL_KEY", required=False),
        "kakao": secret("KAKAO_REST_KEY", required=False),
    }
    load_usage()
    note(f"# 데이터 갱신 보고서 ({NOW.strftime('%Y-%m-%d %H:%M KST')})\n")
    note(f"- 오늘 이미 쓴 호출: {used}")
    regions = load(STATE / "regions.json", {})
    for c in BUSAN_SEED:
        regions.setdefault(c, {"last": "00000000"})["busan"] = True
    purged = purge_kakao_coords(regions)
    if purged:
        note(f"- 카카오 좌표 기록 {purged}건 삭제(카카오 정책: 좌표 저장 불가) — 해당 지역은 공공데이터 좌표로 다시 만듭니다.")
    reset = apply_reset(regions)
    if reset:
        note(f"- 상호가 바뀐 가게 {reset}곳의 옛 카카오 연결을 지우고 새로 찾습니다.")
    done = 0
    kakao_new = 0
    blog_new = 0
    cursor_start = regions.get("_meta", {}).get("cursor", 0)
    fine_start = regions.get("_meta", {}).get("fine_pos", 0)

    def checkpoint() -> None:
        save(STATE / "regions.json", regions)
        save_usage()
        write_manifest(regions)
        REPORT.parent.mkdir(parents=True, exist_ok=True)
        REPORT.write_text("\n".join(report) + "\n", encoding="utf-8")

    def run_regions(codes: list) -> bool:
        """False를 돌려주면 중단(키 문제·한도·시간)."""
        nonlocal done
        down = 0
        for code in codes:
            info = regions[code]
            if not is_stale(info):
                continue
            if time_left() < 1100 or used["general"] >= BUDGET["general"] - 5:  # 나머지 시간은 카카오·블로그 몫
                return False
            try:
                if build_region(code, info, keys):
                    done += 1
                down = 0
            except HttpError as e:
                note(f"  · {code} 실패: {e} {e.body[:160]}")
                if "SERVICE_KEY" in e.body or "SERVICE KEY" in e.body or e.status in (401, 403):
                    note("⚠️ 공공데이터 키 또는 활용신청 문제로 중단합니다.")
                    return False
                down += 1
                if down >= 2:  # 서버가 멈춘 날: 기다리느라 시간을 다 쓰지 않고 카카오·블로그 일을 한다
                    note("⚠️ 공공데이터 서버가 응답하지 않아 다음 실행에서 이어 합니다.")
                    return False
            finally:
                checkpoint()
        return True

    try:
        busan = sorted([c for c in regions if not c.startswith("_") and int(c) in BUSAN],
                       key=lambda c: regions[c].get("last", "0"))
        ok = run_regions(busan)
        if ok:
            discover_regions(regions, keys["general"])
            discover_fine(regions, keys["general"])
            checkpoint()
            others = sorted([c for c in regions if not c.startswith("_") and int(c) not in BUSAN],
                            key=lambda c: (regions[c].get("last", "0"), c))
            run_regions(others)

        # 남은 카카오 한도로 부산부터 매칭을 이어 간다.
        if keys["kakao"] and used["kakao"] < BUDGET["kakao"] and time_left() > 750:
            kakao_new += kakao_stage(regions, keys["kakao"], checkpoint)

        # 새 칸(blog, menu, hours)을 모든 지역 파일에 먼저 붙인다 (호출 없음, 이름 기반 메뉴가 바로 생김)
        for code in [c for c in regions if not c.startswith("_")]:
            path = REGION_DIR / f"{code}.json"
            if not path.exists() or time_left() < 450:
                continue
            data = load(path, {})
            rows_ = data.get("r", [])
            changed = False
            if regions[code].get("geo") != 2:  # 예전 좌표 변환(약 15m 어긋남)으로 만든 좌표를 한 번 고친다
                for r in rows_:
                    la, ln = legacy_fix(r[4] / 1e6, r[5] / 1e6)
                    r[4], r[5] = int(round(la * 1e6)), int(round(ln * 1e6))
                regions[code]["geo"] = 2
                changed = True
            changed |= apply_blog(rows_, load(STATE / "blog" / f"{code}.json", {}))
            name = area_name(rows_, regions[code].get("name", ""))
            if name and (name != data.get("n") or name != regions[code].get("name")):
                data["n"] = regions[code]["name"] = name
                changed = True
            if changed or data.get("cols") != COLS:
                finalize_region(code, data, regions[code])
        checkpoint()

        # 블로그 언급량·추천 메뉴: 부산부터. 처음에는 기존 파일에 새 칸(blog, menu)을 붙이는 것만 해도 이름 기반 메뉴가 생긴다.
        for code in sorted([c for c in regions if not c.startswith("_")], key=lambda c: (0 if int(c) in BUSAN else 1, c)):
            if time_left() < 420:
                break
            path = REGION_DIR / f"{code}.json"
            if not path.exists():
                continue
            bpath = STATE / "blog" / f"{code}.json"
            bstate = load(bpath, {})
            data = load(path, {})
            got = 0
            if keys["kakao"] and used["blog"] < BUDGET["blog"]:
                got = blog_update(data.get("r", []), bstate, keys["kakao"])
                blog_new += got
                if got:
                    save(bpath, bstate)
            changed = apply_blog(data.get("r", []), bstate)
            if changed or data.get("cols") != COLS:
                data["cols"] = COLS
                save(path, data, compact_lines=True)
                blob_ = path.read_bytes()
                regions[code].update({"sha": hashlib.sha256(blob_).hexdigest(), "size": len(blob_)})
                if got:
                    note(f"  · {code} 블로그 확인 {got}곳")
                checkpoint()
    finally:
        codes = [c for c in regions if not c.startswith("_")]
        fresh = sum(1 for c in codes if regions[c].get("count"))
        note(f"\n## 요약\n- 이번 실행에서 갱신한 지역: {done}\n- 데이터가 있는 지역: {fresh}/{len(codes)}")
        note(f"- 오늘 호출 수: 일반 {used['general']}/{BUDGET['general']}, 휴게 {used['rest']}/{BUDGET['rest']}, "
             f"모범 {used['model']}/{BUDGET['model']}, 카카오 {used['kakao']}/{BUDGET['kakao']}, 블로그 {used['blog']}/{BUDGET['blog']}")
        checkpoint()
        # 남은 일이 있고 오늘 한도가 남았으면 다음 실행을 바로 이어 붙인다.
        pending_regions = any(is_stale(regions[c]) for c in codes) or regions.get("_meta", {}).get("cursor", 0) != 0 \
            or fine_pending(regions)
        pending_kakao = keys["kakao"] and used["kakao"] < BUDGET["kakao"] - 100
        pending_blog = keys["kakao"] and used["blog"] < BUDGET["blog"] - 100
        progressed = done > 0 or kakao_new > 0 or blog_new > 0 or regions.get("_meta", {}).get("cursor", 0) != cursor_start \
            or regions.get("_meta", {}).get("fine_pos", 0) != fine_start
        more = progressed and (pending_regions and used["general"] < BUDGET["general"] - 50) or (pending_kakao and kakao_left(regions)) \
            or (pending_blog and blog_new > 0 and blog_left(regions))
        pathlib.Path("reports").mkdir(exist_ok=True)
        (pathlib.Path("reports") / "continue.txt").write_text("yes\n" if more else "no\n", encoding="utf-8")


if __name__ == "__main__":
    main()
