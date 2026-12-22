"""F1DB(https://github.com/f1db/f1db, CC BY 4.0) SQLite 배포본을 Ergast 형식 응답으로 읽는다.

Jolpica·OpenF1은 비상업 조건이라 광고를 붙일 블로그에 쓸 수 없어 바꿨다(2026-12-22). 글 생성 함수가 쓰던
응답 모양({"RaceTable": {"Races": [...]}} 등)은 그대로 두고 데이터만 F1DB에서 가져온다. 출처 표기는 main.F1DB_CREDIT.
"""
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import urllib.request
import zipfile

DB = os.environ.get("F1DB_PATH") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "f1db.db")
RELEASES = "https://github.com/f1db/f1db/releases"  # api.github.com은 공용 IP(GitHub Actions)에서 한도 초과(403)가 난다
ASSET = "f1db-sqlite.zip"
SESSIONS = {"FirstPractice": "free_practice_1", "SecondPractice": "free_practice_2", "ThirdPractice": "free_practice_3",
            "Qualifying": "qualifying", "SprintQualifying": "sprint_qualifying", "Sprint": "sprint_race"}
GP_NAMES = {"Barcelona-Catalunya Grand Prix": "Barcelona Grand Prix", "Mexican Grand Prix": "Mexico City Grand Prix",
            "São Paulo Grand Prix": "Brazilian Grand Prix"}  # 블로그 표기사전(GP_KO)과 이미 쓰는 라벨에 맞춘 이름
STATUS = {"DNF": ("R", "Retired"), "DNS": ("W", "Did not start"), "DSQ": ("D", "Disqualified"), "NC": ("N", "Not classified")}


def _fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "f1db-reader"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def update():
    """새 릴리스가 있으면 받아 체크섬을 확인하고 교체한다. 실패해도 이미 받은 DB가 있으면 그걸로 계속한다."""
    mark = DB + ".version"
    try:
        req = urllib.request.Request(RELEASES + "/latest", method="HEAD", headers={"User-Agent": "f1db-reader"})
        with urllib.request.urlopen(req, timeout=30) as r:
            tag = r.url.rsplit("/", 1)[1]  # .../releases/tag/v2026.23.0 으로 넘어간다
        if not re.fullmatch(r"v\d{4}\.[\w.-]+", tag):
            raise ValueError(f"F1DB 릴리스 태그를 못 읽음: {r.url}")
        if os.path.exists(DB) and os.path.exists(mark) and open(mark).read() == tag:
            return
        blob = _fetch(f"{RELEASES}/download/{tag}/{ASSET}")
        sums = dict(reversed(line.split()) for line in _fetch(f"{RELEASES}/download/{tag}/checksums_sha256.txt").decode().splitlines() if line.strip())
        if hashlib.sha256(blob).hexdigest() != sums[ASSET]:
            raise ValueError("F1DB 체크섬 불일치")
        with open(DB + ".tmp", "wb") as f:
            f.write(zipfile.ZipFile(io.BytesIO(blob)).read("f1db.db"))
        os.replace(DB + ".tmp", DB)
        with open(mark, "w") as f:
            f.write(tag)
        print(f"F1DB 갱신: {tag}")
    except Exception as err:
        if not os.path.exists(DB):
            raise
        print(f"F1DB 갱신 실패, 기존 DB 사용: {err}", file=sys.stderr)


def _rows(sql, args=()):
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        con.row_factory = sqlite3.Row
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def driver_id(name):
    """'antonelli'·'max_verstappen' 같은 예전 id를 F1DB id로 바꾼다. 하나로 정해지지 않으면 ValueError."""
    slug = name.replace("_", "-")
    ids = [r["id"] for r in _rows("select id from driver where id = ? or id like ?", (slug, f"%-{slug}"))]
    if slug in ids:
        return slug
    if len(ids) != 1:
        raise ValueError(f"드라이버를 하나로 정할 수 없음: {name} {ids}")
    return ids[0]


def _num(v):
    return f"{float(v or 0):g}"


def _driver(r, number=None):
    return {"driverId": r["driver_id"], "givenName": r["first_name"], "familyName": r["last_name"].removesuffix(" Jr."),
            "dateOfBirth": r["date_of_birth"], "permanentNumber": number or r["permanent_number"], "code": r["abbreviation"]}


def _constructor(r):
    return {"constructorId": r["constructor_id"], "name": r["constructor_name"]}


def _when(date, time):
    return {"date": date, **({"time": f"{time}:00Z"} if time else {})}


def _race(r):
    out = {"season": str(r["year"]), "round": str(r["round"]), "raceName": GP_NAMES.get(r["gp_name"], r["gp_name"]), **_when(r["date"], r["time"]),
           "Circuit": {"circuitId": r["circuit_id"], "circuitName": r["circuit_name"],
                       "Location": {"locality": r["place_name"], "country": r["country"]}}}
    for key, col in SESSIONS.items():
        if r[col + "_date"]:
            out[key] = _when(r[col + "_date"], r[col + "_time"])
    return out


RACE_SQL = """select r.*, g.full_name gp_name, c.full_name circuit_name, c.place_name, k.name country
  from race r join grand_prix g on g.id = r.grand_prix_id join circuit c on c.id = r.circuit_id join country k on k.id = c.country_id"""
PEOPLE = """d.first_name, d.last_name, d.date_of_birth, d.permanent_number, d.abbreviation, t.name constructor_name"""
JOIN = "join driver d on d.id = x.driver_id join constructor t on t.id = x.constructor_id"


def _result(x):
    text = x["position_text"]
    if text.isdigit():
        # 규정 거리(90%)를 채워 순위는 받았지만 끝까지 달리지 못한 차도 있다
        status = "Retired" if x["race_reason_retired"] else "Lapped" if x["race_gap_laps"] else "Finished"
    else:
        text, status = STATUS.get(text, (text, text))
    # 한 차를 나눠 탄 1950년대 경기는 두 사람이 같은 순위를 받는다. 그때 표시 순번은 서로 다르다
    out = {"number": x["driver_number"], "position": str(x["position_number"] or x["position_display_order"]), "positionText": text,
           "points": _num(x["race_points"]), "Driver": _driver(x, x["driver_number"]), "Constructor": _constructor(x),
           "grid": str(x["race_grid_position_number"] or 0), "gridText": x["race_grid_position_text"] or "-",
           "laps": str(x["race_laps"] or 0), "status": status}
    if status == "Finished" and x["race_time_millis"]:
        first = x["position_display_order"] == 1 or not x["race_gap"]
        out["Time"] = {"millis": str(x["race_time_millis"]), "time": re.sub(r":(\d):", r":0\1:", x["race_time"]) if first else x["race_gap"]}
    if x["fl_time"]:
        out["FastestLap"] = {"rank": str(x["fl_rank"]), "lap": str(x["fl_lap"] or ""), "Time": {"time": x["fl_time"]}}
    return out


def _quali(x):
    out = {"number": x["driver_number"], "position": str(x["position_display_order"]), "Driver": _driver(x, x["driver_number"]), "Constructor": _constructor(x)}
    for k in ("q1", "q2", "q3"):
        if x["qualifying_" + k]:
            out[k.upper()] = x["qualifying_" + k]
    if "Q1" not in out and x["qualifying_time"]:  # 예전의 한 번짜리 예선
        out["Q1"] = x["qualifying_time"]
    return out


def _pit(x):
    return {"driverId": x["driver_id"], "stop": str(x["pit_stop_stop"]), "lap": str(x["pit_stop_lap"]), "duration": x["pit_stop_time"]}


RESOURCES = {"results": ("RACE_RESULT", "Results", _result), "qualifying": ("QUALIFYING_RESULT", "QualifyingResults", _quali),
             "sprint": ("SPRINT_RACE_RESULT", "SprintResults", _result),
             "sprintQualifying": ("SPRINT_QUALIFYING_RESULT", "SprintQualifyingResults", _quali),
             "pitstops": ("PIT_STOP", "PitStops", _pit)}


def _sessions(resource, where, args, pos):
    kind, key, conv = RESOURCES[resource]
    sql = f"""select x.*, {PEOPLE}, f.fastest_lap_time fl_time, f.fastest_lap_lap fl_lap, f.position_display_order fl_rank
      from race_data x join race r on r.id = x.race_id {JOIN}
      left join race_data f on x.type = 'RACE_RESULT' and f.race_id = x.race_id and f.type = 'FASTEST_LAP' and f.driver_id = x.driver_id
      where x.type = '{kind}' {where}""" + (" and x.position_number = ?" if pos else "") + " order by r.year, r.round, x.position_display_order"
    by = {}
    for x in _rows(sql, args + ([int(pos)] if pos else [])):
        got = by.setdefault(x["race_id"], [])
        if not any(p is not x and p["driver_id"] == x["driver_id"] and p["position_display_order"] == x["position_display_order"] for p in got):
            got.append(x)  # 가장 빠른 랩이 여러 번 적힌 예전 경기에서 같은 결과 행이 겹치지 않게 한다
    if not by:
        return []
    races = _rows(f"{RACE_SQL} where r.id in ({','.join('?' * len(by))}) order by r.year, r.round", list(by))
    return [{**_race(r), key: [conv(x) for x in by[r["id"]]]} for r in races]


def _standings(kind, season, rnd, pos):
    """라운드 직후 순위표. 라운드가 없으면 그 시즌 마지막, 현재 시즌이 아직 안 열렸으면 지난 시즌 마지막."""
    who = "driver" if kind == "driverStandings" else "constructor"
    table = f"race_{who}_standing"
    race = _rows(f"""select r.id, r.year, r.round from race r where exists (select 1 from {table} s where s.race_id = r.id)
      and r.year <= ? and (? is null or (r.year = ? and r.round = ?)) order by r.year desc, r.round desc limit 1""", (season, rnd, season, rnd))
    if not race:
        return []
    race = race[0]
    wins, team, number = {}, {}, {}
    for x in _rows("""select x.driver_id, x.constructor_id, x.position_number, x.driver_number, t.name constructor_name from race_result x
          join race r on r.id = x.race_id join constructor t on t.id = x.constructor_id where r.year = ? and r.round <= ? order by r.round""",
                   (race["year"], race["round"])):
        wins[x[f"{who}_id"]] = wins.get(x[f"{who}_id"], 0) + (x["position_number"] == 1)
        number[x["driver_id"]] = x["driver_number"]
        team.setdefault(x["driver_id"], {})[x["constructor_id"]] = _constructor(x)
    join = ("join driver d on d.id = s.driver_id" if who == "driver" else "join constructor t on t.id = s.constructor_id")
    cols = ("d.first_name, d.last_name, d.date_of_birth, d.permanent_number, d.abbreviation" if who == "driver" else "t.name constructor_name")
    out = []
    for s in _rows(f"select s.*, {cols} from {table} s {join} where s.race_id = ? order by s.position_display_order", (race["id"],)):
        if pos and s["position_number"] != int(pos):
            continue
        row = {"position": str(s["position_display_order"]), "positionText": s["position_text"], "points": _num(s["points"]),
               "wins": str(wins.get(s[f"{who}_id"], 0))}
        if who == "driver":
            row.update(Driver=_driver(s, number.get(s["driver_id"])), Constructors=list(team.get(s["driver_id"], {}).values()))
        else:
            row["Constructor"] = _constructor(s)
        out.append(row)
    key = "DriverStandings" if who == "driver" else "ConstructorStandings"
    return [{"season": str(race["year"]), "round": str(race["round"]), key: out}]


def get(path):
    """Ergast 경로('/current/last/results.json', '/circuits/yeongam/results/1.json')를 받아 같은 모양으로 돌려준다."""
    path, _, query = path.partition("?")
    parts = [p for p in re.sub(r"\.json$", "", path).split("/") if p]
    where, args, season, rnd, pos = "", [], None, None, None
    if parts and (parts[0] == "current" or re.fullmatch(r"\d{4}", parts[0])):
        p = parts.pop(0)
        season = int(p) if p != "current" else _rows("select max(year) y from race")[0]["y"]
        if parts and parts[0] == "last":
            parts.pop(0)
            last = _rows("select r.year, r.round from race r join race_result x on x.race_id = r.id order by r.date desc limit 1")[0]
            season, rnd = last["year"], last["round"]
        elif parts and parts[0].isdigit():
            rnd = int(parts.pop(0))
        where, args = " and r.year = ?", [season]
        if rnd is not None:
            where, args = where + " and r.round = ?", args + [rnd]
    if parts and parts[-1].isdigit():
        pos = parts.pop()
    resource = parts.pop() if len(parts) % 2 else None
    filters = dict(zip(parts[::2], parts[1::2]))
    if set(filters) - {"circuits", "drivers"}:
        raise ValueError(f"지원하지 않는 경로: {path}")
    if "circuits" in filters:
        where, args = where + " and r.circuit_id = ?", args + [filters["circuits"]]
    if resource in RESOURCES:
        if "drivers" in filters:
            where, args = where + " and x.driver_id = ?", args + [driver_id(filters["drivers"])]
        races = _sessions(resource, where, args, pos)
        total = sum(len(r[RESOURCES[resource][1]]) for r in races)
        q = dict(kv.split("=") for kv in query.split("&") if kv)
        if int(q.get("offset", 0)):  # 한 번에 전부 돌려주므로 다음 쪽은 없다
            races = []
        return {"total": str(total), "RaceTable": {"Races": races}}
    if resource in ("driverStandings", "constructorStandings"):
        return {"StandingsTable": {"StandingsLists": _standings(resource, season, rnd, pos)}}
    if resource is None and season and not filters:
        races = [_race(r) for r in _rows(f"{RACE_SQL} where 1 {where} order by r.round", args)]
        return {"total": str(len(races)), "RaceTable": {"Races": races}}
    if resource is None and list(filters) == ["drivers"]:
        d = _rows("select d.*, d.id driver_id from driver d where id = ?", (driver_id(filters["drivers"]),))
        return {"DriverTable": {"Drivers": [_driver(r) for r in d]}}
    if resource in ("drivers", "constructors") and season:
        one = resource[:-1]
        races = _sessions("results", where, args, None)
        got = {x[one.title()][one + "Id"]: x[one.title()] for r in races for x in r["Results"]}
        return {"DriverTable": {"Drivers": list(got.values())}} if one == "driver" else {"ConstructorTable": {"Constructors": list(got.values())}}
    raise ValueError(f"지원하지 않는 경로: {path}")


def export(out):
    """테마(브라우저)가 읽을 JSON을 Ergast 주소 모양 그대로 out 아래에 쓴다. 경기별 결과는 블로그가 다루는 2026년부터 시즌마다 둔다."""
    paths = ["/current.json", "/current/last/results.json", "/current/driverStandings.json", "/current/constructorStandings.json"]
    paths += [f"/current/results/{n}.json" for n in (1, 2, 3)]
    seasons = range(2026, _rows("select max(year) y from race")[0]["y"] + 1)
    paths += [f"/{y}.json" for y in seasons]
    for r in (r for y in seasons for r in get(f"/{y}.json")["RaceTable"]["Races"]):
        paths += [f"/{r['season']}/{r['round']}/{k}.json" for k in ("results", "qualifying", "sprint", "sprintQualifying", "driverStandings")]
        paths.append(f"/circuits/{r['Circuit']['circuitId']}/results/1.json")
    for p in dict.fromkeys(paths):
        dst = out + p
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "w") as f:
            json.dump({"MRData": get(p)}, f, ensure_ascii=False, separators=(",", ":"))


if __name__ == "__main__":  # python f1db.py <출력 폴더>
    update()
    export(sys.argv[1])
