"""
load_price_books.py - loads supplier matrix price books into HubSpot for the Matrix prices card.

How it's used
  The Pricing team drops a supplier's price file (.xlsx or .csv, standard "UD" upload template)
  into the HubSpot file manager folder "Price books/Incoming". The GitHub Action
  (.github/workflows/price-books.yml) runs this script every 15 minutes, and on demand:
    1. reads each new file and checks it (columns, row count, rate ranges, dates)
    2. converts it to one JSON book per supplier, fuel, contract type and region
    3. uploads the books as PRIVATE files to "Price books/Live"
    4. adds them to the HubDB table price_books as "live", marks the books they replace "superseded",
       and publishes the table
    5. moves the source file to "Price books/Processed" (or "Price books/Failed" with the reason)

Safe by default: DRY_RUN=true reads and checks files and prints what it would do, writing nothing.
Local test without HubSpot:  python load_price_books.py --local FILE.xlsx [FILE2 ...]  (writes ./out/*.json)

Credentials, either of:
  HUBSPOT_PERSONAL_ACCESS_KEY (+ HUBSPOT_ACCOUNT_ID): the HubSpot CLI personal access key already used for
    deploys. It is exchanged for a short-lived access token. The key needs the Files and HubDB scopes.
  HUBSPOT_PRICEBOOK_TOKEN: a private app token with the scopes files, hubdb (used if set).
"""
import io, json, os, re, sys, time, datetime as dt
import requests
import pandas as pd

DRY_RUN = os.getenv("DRY_RUN", "true").lower() != "false"
TOKEN = os.getenv("HUBSPOT_PRICEBOOK_TOKEN", "")
PAK = os.getenv("HUBSPOT_PERSONAL_ACCESS_KEY", "")
ACCOUNT_ID = os.getenv("HUBSPOT_ACCOUNT_ID", "")
BASE = "https://api.hubapi.com"
TABLE = "price_books"
FOLDERS = {"incoming": "/Price books/Incoming", "live": "/Price books/Live",
           "processed": "/Price books/Processed", "failed": "/Price books/Failed"}

# Supplier code in the file name (UD_<broker>_<CODE>_<fuel>_<ACQ|REN>_<ddmmyy>) -> supplier name.
# Read from Troo's single supplier list: the HubDB table supplier_code_map ("pricebook_codes" column),
# or hubdb/suppliers.csv in this repo when HubDB can't be read. Add a new supplier's file code there.
SUPPLIER_CSV = os.path.join(os.path.dirname(os.path.abspath(__file__)), "suppliers.csv")
SUPPLIER_CODES = {}


def _codes_from(rows):
    out = {}
    for r in rows:
        for c in re.split(r"[;,]", str(r.get("pricebook_codes") or "")):
            if c.strip() and r.get("name"):
                out[c.strip().upper()] = str(r["name"]).strip()
    return out


def load_supplier_codes(from_hubdb=True):
    """Fill SUPPLIER_CODES from HubDB (the master list), falling back to suppliers.csv."""
    import csv
    codes = {}
    if from_hubdb:
        try:
            r = call("GET", "/cms/v3/hubdb/tables/supplier_code_map/rows", params={"limit": 1000})
            if r is not None and r.status_code == 200:
                codes = _codes_from([x.get("values", {}) for x in r.json().get("results", [])])
        except Exception as e:  # HubDB unreachable: use the copy in the repo
            print(f"Supplier list: HubDB not readable ({e}); using suppliers.csv")
    source = "HubDB supplier_code_map"
    if not codes:
        with open(SUPPLIER_CSV, newline="", encoding="utf-8") as fh:
            codes = _codes_from(list(csv.DictReader(fh)))
        source = "hubdb/suppliers.csv"
    SUPPLIER_CODES.clear()
    SUPPLIER_CODES.update(codes)
    print(f"Supplier list: {len(codes)} price-book file codes from {source}")

# Book columns, in the order written to each JSON book (all-empty columns are dropped per book)
COLS = ["product", "rate_type", "profile", "band", "voltage", "exit_zone", "aq_min", "aq_max", "term",
        "start_from", "start_to", "unit", "day", "night", "ew", "sc_p_day", "kva_p_kva_month", "green",
        "end_date", "dd", "amr", "credit_min", "credit_max", "mop"]

RATE_STRUCTURES = {"standard": "single", "daynight": "daynight", "eveningandweekend": "ew", "eveningweekendandnight": "ewn"}
VOLTAGES = {"hvhh": "High voltage", "lvhh": "Low voltage", "lvsubhh": "LV substation", "lvnetworknoncthh": "LV network non-CT"}
SANE = {"rate": (1.0, 150.0), "sc": (0.0, 200000.0), "kva": (0.0, 1000.0)}  # p/kWh, p/day (HV sites run to ~141,000), p/kVA/month

# ---------------------------------------------------------------- Corona Energy MHHS price book
# Corona's own format (CE_PPB_..._Flat_File_MHHS_<date>.xlsb, or the NewPricebook sheet of its Interface
# workbook). Priced by connection type + network charging band (from distributor + line loss factor) and
# rate structure (from the meter's SSC), not by profile class. Prices are base: Troo's uplift goes on top.
CORONA_ZONES = {"_A": "10", "_B": "11", "_C": "12", "_D": "13", "_E": "14", "_F": "15", "_G": "16",
                "_P": "17", "_N": "18", "_J": "19", "_H": "20", "_K": "21", "_L": "22", "_M": "23"}
CORONA_CONN = {"WC": "Whole current", "DA": "Domestic aggregated", "LV": "Low voltage", "LS": "LV substation", "HV": "High voltage"}
CORONA_HH_CONN = {"LV", "LS", "HV"}                         # site-specific (half-hourly) connections
CORONA_RATES = {"STD": "single", "DN": "daynight", "EWE": "ew", "EWN": "ewn", "OP": "offpeak"}
CORONA_LOOKUP_CSV = os.path.join(os.path.dirname(os.path.abspath(__file__)), "corona_lookups.json")


def is_corona(df):
    return {"tariff code", "supply zone", "rate 1 pkwh"} <= set(df.columns)


def corona_lookups(data=None):
    """Connection type (distributor_LLF -> e.g. 'WC1') and rate structure (SSC -> 'DN') tables from Corona's
    Interface workbook when it is the file being loaded, else the copy saved in the repo."""
    if data is not None:
        try:
            ct = pd.read_excel(io.BytesIO(data), sheet_name="Connection Type Lookup", engine="pyxlsb", dtype=str)
            rs = pd.read_excel(io.BytesIO(data), sheet_name="Rate Structure Lookup", engine="pyxlsb")
            conn = {str(r["UID"]).strip(): str(r["CONNECTION_TYPE_2 & TCR_BAND"]).strip() for _, r in ct.iterrows()
                    if isinstance(r.get("UID"), str) and isinstance(r.get("CONNECTION_TYPE_2 & TCR_BAND"), str)}
            ssc = {str(int(r["STANDARD_SETTLEMENT_CONFIG"])).zfill(4): str(r["Tariff Type"]).strip("_ ").upper()
                   for _, r in rs.iterrows() if pd.notna(r.get("STANDARD_SETTLEMENT_CONFIG")) and isinstance(r.get("Tariff Type"), str)}
            if conn and ssc:
                return {"conn": conn, "ssc": ssc, "source": "Interface workbook"}
        except Exception:
            pass
    with open(CORONA_LOOKUP_CSV) as fh:
        d = json.load(fh)
    d["source"] = "saved copy (hubdb/corona_lookups.json)"
    return d


def xl_date(v):
    if v is None or (isinstance(v, float) and pd.isna(v)) or v == "":
        return None
    if isinstance(v, (int, float)):
        return (dt.date(1899, 12, 30) + dt.timedelta(days=int(v))).isoformat()
    return iso(v)


def transform_corona(df, lookups):
    """Corona frame -> list of parts (fuel, rows, meta_extra), plus quote window, version and notes."""
    rows = {"E": [], "HH": []}
    skipped = {"End of Curve (no contract length)": 0, "rate structure not used for half-hourly": 0}
    for r in df.to_dict("records"):
        code = str(r.get("tariff code") or "")
        parts = code.split("_")
        if len(parts) < 4 or not r.get("supply zone"):
            continue
        conn, band, rs = parts[1], parts[2], (parts[3] or "").upper()
        if str(r.get("tariff length months")).strip().upper() == "E":
            skipped["End of Curve (no contract length)"] += 1
            continue
        fuel = "HH" if conn in CORONA_HH_CONN else "E"
        rate_type = CORONA_RATES.get(rs)
        if rate_type is None:
            raise ValueError(f"Unknown Corona rate structure '{rs}' in tariff {code}")
        r1, r2, r3 = num(r.get("rate 1 pkwh")), num(r.get("rate 2 pkwh")), num(r.get("rate 3 pkwh"))
        nz = lambda v: v if v else None
        out = {c: None for c in COLS}
        name = str(r.get("tariff name") or "")
        out.update({
            "product": re.sub(r"^\d+ - Months - ", "", name).strip() or code,
            "band": band, "voltage": CORONA_CONN.get(conn, conn),
            "aq_min": num(r.get("minimum consumption kwh")), "aq_max": num(r.get("maximum consumption kwh")),
            "term": int(float(r.get("tariff length months"))),
            "start_from": xl_date(r.get("first supply start date")), "start_to": xl_date(r.get("last supply start date")),
            "green": str(r.get("green tariff") or "").strip().upper() == "Y",
            "dd": str(r.get("payment") or "").strip().upper() == "DD",
            "sc_p_day": num(r.get("daily charge pence/day") if "daily charge pence/day" in r else r.get("daily charge pday")),
        })
        kva = num(r.get("availibility standing charge (£/kva/month)"))
        out["kva_p_kva_month"] = round(kva * 100, 4) if kva else None   # Corona gives £/kVA/month; books hold pence
        if fuel == "HH":
            if rate_type not in ("single", "daynight"):
                skipped["rate structure not used for half-hourly"] += 1
                continue
            out.update({"rate_type": "hh", "unit": r1 if rate_type == "single" else None,
                        "day": r1 if rate_type == "daynight" else None, "night": nz(r2) if rate_type == "daynight" else None})
        elif rate_type == "single" or rate_type == "offpeak":
            out.update({"rate_type": rate_type, "unit": r1})
        elif rate_type == "daynight":
            out.update({"rate_type": rate_type, "day": r1, "night": nz(r2)})
        elif rate_type == "ew":
            out.update({"rate_type": rate_type, "day": r1, "ew": nz(r2)})
        else:  # ewn: Corona's rate 2 is the night rate (cheapest), rate 3 evening/weekend
            out.update({"rate_type": rate_type, "day": r1, "night": nz(r2), "ew": nz(r3)})
        out["region"] = CORONA_ZONES.get(str(r["supply zone"]).strip().upper())
        if not out["region"]:
            raise ValueError(f"Unknown Corona supply zone '{r['supply zone']}'")
        rows[fuel].append(out)
    ssc = {k: CORONA_RATES.get(v) for k, v in lookups["ssc"].items() if CORONA_RATES.get(v)}
    parts = []
    for fuel, rs in rows.items():
        if rs:
            parts.append((fuel, rs, {"match": "corona", "conn_map": lookups["conn"], "ssc_map": ssc,
                                     "conn_names": CORONA_CONN, "lookup_source": lookups["source"]}))
    on_sale = [xl_date(v) for v in df.get("on sale from", pd.Series(dtype=object)).dropna()]
    off_sale = [xl_date(v) for v in df.get("on sale to", pd.Series(dtype=object)).dropna()]
    created = [xl_date(v) for v in df.get("date created", pd.Series(dtype=object)).dropna()]
    notes = [f"{n} {why} rows left out" for why, n in skipped.items() if n]
    notes.append(f"lookups from the {lookups['source']}")
    return parts, (max(off_sale) if off_sale else None), (min(on_sale) if on_sale else None), (max(created) if created else None), notes


def corona_supplier(df):
    names = {str(v).strip() for v in df["supplier"].dropna()}
    if len(names) != 1:
        raise ValueError(f"Corona file has {len(names) or 'no'} supplier names: {', '.join(sorted(names))}")
    return names.pop()



# ---------------------------------------------------------------- reading a UD template file
def parse_name(name):
    """UD_Soar_YU_ELE_ACQ_241126.xlsx -> ('Yu Energy', 'ACQ'). HH_ prefix is allowed."""
    stem = re.sub(r"\.(xlsx|xlsb|xls|csv)$", "", os.path.basename(name), flags=re.I)
    parts = [p for p in stem.split("_") if p]
    if parts and parts[0].upper() == "HH":
        parts = parts[1:]
    if len(parts) < 4 or parts[0].upper() != "UD":
        raise ValueError(f"File name '{name}' doesn't follow UD_<broker>_<supplier>_<fuel>_<ACQ|REN>_<ddmmyy>")
    code = parts[2].upper()
    if not SUPPLIER_CODES:
        load_supplier_codes(from_hubdb=False)
    if code not in SUPPLIER_CODES:
        raise ValueError(f"Unknown supplier code '{code}' in '{name}'. Add it to the supplier's pricebook_codes in the supplier list (HubDB supplier_code_map)")
    ctype = next((p.upper() for p in parts[3:] if p.upper() in ("ACQ", "REN")), "ANY")
    return SUPPLIER_CODES[code], ctype


def read_frame(name, data):
    low = name.lower()
    if low.endswith(".csv"):
        df = pd.read_csv(io.BytesIO(data))
    elif low.endswith(".xlsb"):
        sheets = pd.ExcelFile(io.BytesIO(data), engine="pyxlsb").sheet_names
        sheet = "NewPricebook" if "NewPricebook" in sheets else sheets[0]   # Corona Interface workbook, or a flat file
        df = pd.read_excel(io.BytesIO(data), sheet_name=sheet, engine="pyxlsb")
    else:
        df = pd.read_excel(io.BytesIO(data))
    df = df.loc[:, [not str(c).startswith("Unnamed") for c in df.columns]]
    df.columns = [str(c).strip().lower() for c in df.columns]
    if "tariff code (brown)" in df.columns:   # Interface workbook's sheet uses slightly different headings
        df = df.rename(columns={"tariff code (brown)": "tariff code", "tariff name (brown)": "tariff name", "daily charge pday": "daily charge pence/day"})
    return df.dropna(how="all")


def iso(v):
    if v is None or (isinstance(v, float) and pd.isna(v)) or v == "":
        return None
    if isinstance(v, (pd.Timestamp, dt.datetime, dt.date)):
        return pd.Timestamp(v).strftime("%Y-%m-%d")
    s = str(v).strip()
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%Y-%m-%d %H:%M:%S"):
        try:
            return dt.datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    raise ValueError(f"Unreadable date '{s}'")


def num(v):
    return None if v is None or (isinstance(v, float) and pd.isna(v)) or v == "" else float(v)


def boolish(v):
    if v is None or (isinstance(v, float) and pd.isna(v)) or v == "":
        return None
    return str(v).strip().lower() in ("true", "1", "yes", "y")


def split_band(text, mapping):
    """'DayNight Band 2' -> ('daynight', '2'); 'LVHH Band 1' -> ('Low voltage', '1')"""
    m = re.match(r"^\s*(.+?)\s+band\s+(\d)\s*$", str(text), flags=re.I)
    key, band = (m.group(1), m.group(2)) if m else (str(text), None)
    key = re.sub(r"[^a-z]", "", key.lower())
    if key not in mapping:
        raise ValueError(f"Unknown rate structure / voltage type '{text}'")
    return mapping[key], band


def transform(df):
    """UD template frame -> (fuel, rows as dicts with 'region', quote window, version)."""
    need = {"contractduration", "minimumannualconsumption", "maximumannualconsumption", "minimumcontractstartdate",
            "maximumcontractstartdate", "maximumvalidquotedate", "productname", "standingcharge"}
    missing = need - set(df.columns)
    if missing:
        raise ValueError(f"Missing columns: {', '.join(sorted(missing))}")
    if "voltagetype" in df.columns:
        fuel = "HH"
    elif "utility" in df.columns and df["utility"].astype(str).str.lower().eq("gas").all():
        fuel = "G"
    else:
        fuel = "E"
    rows = []
    for r in df.to_dict("records"):
        g = lambda k: r.get(k)
        out = {c: None for c in COLS}
        out.update({
            "product": str(g("productname")).strip(),
            "aq_min": num(g("minimumannualconsumption")), "aq_max": num(g("maximumannualconsumption")),
            "term": int(num(g("contractduration")) or 0) or None,
            "start_from": iso(g("minimumcontractstartdate")), "start_to": iso(g("maximumcontractstartdate")),
            "green": boolish(g("greenenergy")), "end_date": iso(g("fixedcontractenddate")),
            "dd": None if not g("paymentmethod") or pd.isna(g("paymentmethod")) else str(g("paymentmethod")).lower().startswith("direct"),
            "amr": boolish(g("amr")), "credit_min": num(g("minimumcreditscore")), "credit_max": num(g("maximumcreditscore")),
            "mop": boolish(g("mopinclusive")),
        })
        sc_type = str(g("standingchargetype") or "").strip().lower()
        out["sc_p_day"] = 0.0 if sc_type == "nsc" else num(g("standingcharge"))
        if fuel == "G":
            region = str(g("ldz")).strip().upper()
            out.update({"rate_type": "single", "exit_zone": None if pd.isna(g("exitzone")) else str(g("exitzone")).strip().upper(),
                        "unit": num(g("unitrate"))})
        elif fuel == "HH":
            region = str(int(num(g("dnoid"))))
            out["voltage"], out["band"] = split_band(g("voltagetype"), VOLTAGES)
            out.update({"rate_type": "hh", "day": num(g("dayrate")), "night": num(g("nightrate")),
                        "kva_p_kva_month": num(g("capacitycharge"))})
        else:
            region = str(int(num(g("dnoid"))))
            out["rate_type"], out["band"] = split_band(g("ratestructure"), RATE_STRUCTURES)
            out["profile"] = None if pd.isna(g("profileclass")) else str(int(num(g("profileclass")))).zfill(2)
            day, night, ew, unit = num(g("dayrate")), num(g("nightrate")), num(g("eveningweekendrate")), num(g("unitrate"))
            if out["rate_type"] == "single":
                unit = unit if unit is not None else day  # UD files put the single rate in dayrate
                day = None
            out.update({"unit": unit, "day": day, "night": night, "ew": ew})
        out["region"] = region
        rows.append(out)
    quote_by = max(iso(v) for v in df["maximumvalidquotedate"].dropna())
    valid_from = min(iso(v) for v in df["minimumvalidquotedate"].dropna()) if "minimumvalidquotedate" in df else None
    version = iso(df["version"].dropna().iloc[0]) if "version" in df and df["version"].notna().any() else None
    return fuel, rows, quote_by, valid_from, version


def check(rows, quote_by, today):
    """Returns (errors, notes). Any error stops the file loading."""
    errors, notes = [], []
    if not rows:
        errors.append("No rows")
    lo, hi = SANE["rate"]
    bad = [r for r in rows if any(r[k] is not None and not lo <= r[k] <= hi for k in ("unit", "day", "night", "ew"))]
    if bad:
        errors.append(f"{len(bad)} rows have a unit rate outside {lo}-{hi}p/kWh")
    no_rate = [r for r in rows if all(r[k] is None for k in ("unit", "day", "night", "ew"))]
    if no_rate:
        errors.append(f"{len(no_rate)} rows have no unit rate")
    lo, hi = SANE["sc"]
    if any(r["sc_p_day"] is not None and not lo <= r["sc_p_day"] <= hi for r in rows):
        errors.append(f"Standing charges outside {lo}-{hi}p/day")
    lo, hi = SANE["kva"]
    if any(r["kva_p_kva_month"] is not None and not lo <= r["kva_p_kva_month"] <= hi for r in rows):
        errors.append(f"Capacity charges outside {lo}-{hi}p/kVA/month")
    if any(r["term"] is None and r["end_date"] is None for r in rows):
        errors.append("Rows with neither a contract length nor a fixed end date")
    if quote_by and quote_by < today:
        errors.append(f"Prices could only be quoted until {quote_by}")
    notes.append(f"{len(rows)} rows")
    return errors, notes


def books_from(supplier, ctype, fuel, rows, quote_by, valid_from, version, source, extra=None):
    by_region = {}
    for r in rows:
        by_region.setdefault(r["region"], []).append(r)
    books = []
    for region, rs in sorted(by_region.items()):
        cols = [c for c in COLS if any(x[c] is not None for x in rs)]
        meta = {"supplier": supplier, "contract_type": ctype, "fuel": fuel, "region": region, "quote_by": quote_by,
                "valid_from": valid_from, "version": version, "source": source, "rows": len(rs)}
        if extra:
            meta.update(extra)
            if "conn_map" in extra:   # only this distributor's line loss factors
                meta["conn_map"] = {k: v for k, v in extra["conn_map"].items() if k.split("_")[0] == region}
        books.append({"meta": meta, "cols": cols, "rows": [[x[c] for c in cols] for x in rs]})
    return books


def book_file_name(b):
    m = b["meta"]
    slug = re.sub(r"[^a-z0-9]+", "-", m["supplier"].lower()).strip("-")
    return f"{slug}_{m['fuel']}_{m['contract_type']}_{m['region']}_{(m['version'] or m['valid_from'] or '').replace('-', '')}_{int(time.time())}.json"


# ---------------------------------------------------------------- HubSpot
H = {"Authorization": f"Bearer {TOKEN}"}
_pak_expires = 0.0


def pak_token():
    """Exchange the CLI personal access key for an access token (what `hs` does)."""
    global _pak_expires
    q = f"?portalId={ACCOUNT_ID}" if ACCOUNT_ID else ""
    r = requests.post(f"{BASE}/localdevauth/v1/auth/refresh{q}",
                      json={"encodedOAuthRefreshToken": PAK}, timeout=60)
    if r.status_code != 200:
        sys.exit(f"Personal access key exchange failed: {r.status_code} {r.text[:300]}")
    j = r.json()
    groups = j.get("scopeGroups") or []
    if groups and not any("hubdb" in g for g in groups):
        print("WARNING: the personal access key has no HubDB scope - regenerate it with HubDB and Files ticked")
    _pak_expires = j.get("expiresAtMillis", 0) / 1000 or time.time() + 1500
    H["Authorization"] = f"Bearer {j['oauthAccessToken']}"


def call(method, path, **kw):
    r = None
    extra = kw.pop("headers", {})
    for a in range(5):
        if not TOKEN and PAK and time.time() > _pak_expires - 120:
            pak_token()
        r = requests.request(method, BASE + path, headers={**H, **extra}, timeout=120, **kw)
        if r.status_code == 401 and not TOKEN and PAK:
            pak_token()
            continue
        if r.status_code == 403 and "scope" in r.text.lower():
            sys.exit(f"Missing scope for {method} {path}: {r.text[:300]}")
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(int(r.headers.get("Retry-After", 2 ** a)))
            continue
        return r
    return r


def folder_id(path, create=True):
    r = call("GET", f"/files/v3/files/stat/{requests.utils.quote(path.lstrip('/'))}")
    if r.status_code == 200 and r.json().get("folder"):
        return r.json()["folder"]["id"]
    if not create:
        return None
    parent, name = path.rsplit("/", 1)
    body = {"name": name}
    if parent:
        body["parentPath"] = parent
    r = call("POST", "/files/v3/folders", json=body)
    if r.status_code not in (200, 201):
        raise RuntimeError(f"Couldn't create folder {path}: {r.status_code} {r.text[:200]}")
    return r.json()["id"]


def incoming_files(fid):
    out, after = [], None
    while True:
        params = {"parentFolderIds": fid, "limit": 100}
        if after:
            params["after"] = after
        r = call("GET", "/files/v3/files/search", params=params)
        if r.status_code != 200:
            raise RuntimeError(f"File search failed: {r.status_code} {r.text[:200]}")
        d = r.json()
        out += [f for f in d.get("results", []) if re.search(r"\.(xlsx|xlsb|xls|csv)$", f.get("name", "") + "." + f.get("extension", ""), re.I)]
        after = d.get("paging", {}).get("next", {}).get("after")
        if not after:
            return out


def download(f):
    r = call("GET", f"/files/v3/files/{f['id']}/signed-url")
    url = r.json().get("url") if r.status_code == 200 else f.get("url")
    d = requests.get(url, timeout=300)
    d.raise_for_status()
    return d.content


def upload_book(book, live_folder_id):
    name = book_file_name(book)
    files = {"file": (name, json.dumps(book, separators=(",", ":")).encode(), "application/json")}
    data = {"folderId": live_folder_id, "options": json.dumps({"access": "PRIVATE", "overwrite": False})}
    r = call("POST", "/files/v3/files", files=files, data=data)
    if r.status_code not in (200, 201):
        raise RuntimeError(f"Upload of {name} failed: {r.status_code} {r.text[:200]}")
    return r.json()


def move(f, target_folder_id):
    call("PATCH", f"/files/v3/files/{f['id']}", json={"parentFolderId": target_folder_id})


def index_rows():
    rows, after = [], None
    while True:
        r = call("GET", f"/cms/v3/hubdb/tables/{TABLE}/rows/draft", params={"limit": 1000, **({"after": after} if after else {})})
        if r.status_code != 200:
            raise RuntimeError(f"HubDB read failed: {r.status_code} {r.text[:200]}")
        d = r.json()
        rows += d.get("results", [])
        after = d.get("paging", {}).get("next", {}).get("after")
        if not after:
            return rows


INDEX_COLUMNS = ["book_id", "supplier", "fuel", "region", "contract_type", "valid_from", "quote_by", "file_url",
                 "row_count", "status", "loaded_at", "source_file", "checks"]


def ensure_table():
    """Create the price_books index in an account that doesn't have it yet (a new sandbox)."""
    r = call("GET", f"/cms/v3/hubdb/tables/{TABLE}")
    if r.status_code == 200:
        return
    if r.status_code != 404:
        raise RuntimeError(f"HubDB table check failed: {r.status_code} {r.text[:200]}")
    body = {"name": TABLE, "label": "Matrix price books", "useForPages": False, "allowPublicApiAccess": False,
            "columns": [{"name": c, "label": c.replace("_", " ").capitalize(), "type": "TEXT"} for c in INDEX_COLUMNS]}
    r = call("POST", "/cms/v3/hubdb/tables", json=body)
    if r.status_code not in (200, 201):
        raise RuntimeError(f"Couldn't create HubDB table {TABLE}: {r.status_code} {r.text[:200]}")
    call("POST", f"/cms/v3/hubdb/tables/{TABLE}/draft/publish")
    print(f"Created HubDB table {TABLE}")


def write_index(new_books, uploaded, source_label, checks_text):
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    existing = index_rows()
    supersede = []
    for b in new_books:
        m = b["meta"]
        for row in existing:
            v = row.get("values", {})
            if (v.get("status") == "live" and v.get("supplier") == m["supplier"] and v.get("fuel") == m["fuel"]
                    and str(v.get("region")) == m["region"] and (v.get("contract_type") or "ANY") == m["contract_type"]):
                supersede.append(row["id"])
    if supersede:
        r = call("POST", f"/cms/v3/hubdb/tables/{TABLE}/rows/draft/batch/update",
                 json={"inputs": [{"id": i, "values": {"status": "superseded"}} for i in set(supersede)]})
        if r.status_code not in (200, 207):
            raise RuntimeError(f"HubDB update failed: {r.status_code} {r.text[:200]}")
    inputs = []
    for b, f in zip(new_books, uploaded):
        m = b["meta"]
        inputs.append({"values": {
            "book_id": str(f["id"]), "supplier": m["supplier"], "fuel": m["fuel"], "region": m["region"],
            "contract_type": m["contract_type"], "valid_from": m["valid_from"] or "", "quote_by": m["quote_by"] or "",
            "file_url": f.get("url", ""), "row_count": str(m["rows"]), "status": "live", "loaded_at": now,
            "source_file": source_label, "checks": checks_text}})
    for i in range(0, len(inputs), 100):
        r = call("POST", f"/cms/v3/hubdb/tables/{TABLE}/rows/draft/batch/create", json={"inputs": inputs[i:i + 100]})
        if r.status_code not in (200, 201, 207):
            raise RuntimeError(f"HubDB insert failed: {r.status_code} {r.text[:200]}")
    r = call("POST", f"/cms/v3/hubdb/tables/{TABLE}/draft/publish")
    if r.status_code not in (200, 201):
        raise RuntimeError(f"HubDB publish failed: {r.status_code} {r.text[:200]}")
    return len(set(supersede))


# ---------------------------------------------------------------- main
def process(name, data, today):
    """-> supplier, ctype, parts [(fuel, rows, meta_extra)], quote_by, valid_from, version, errors, notes"""
    df = read_frame(name, data)
    if is_corona(df):
        supplier, ctype = corona_supplier(df), "ANY"
        lookups = corona_lookups(data if name.lower().endswith(".xlsb") else None)
        parts, quote_by, valid_from, version, extra_notes = transform_corona(df, lookups)
    else:
        supplier, ctype = parse_name(name)
        fuel, rows, quote_by, valid_from, version = transform(df)
        parts, extra_notes = [(fuel, rows, None)], []
    errors, notes = check([r for _, rs, _ in parts for r in rs], quote_by, today)
    return supplier, ctype, parts, quote_by, valid_from, version, errors, notes + extra_notes


def all_books(supplier, ctype, parts, quote_by, valid_from, version, source):
    return [b for fuel, rows, extra in parts for b in books_from(supplier, ctype, fuel, rows, quote_by, valid_from, version, source, extra)]


def run_local(paths):
    today = dt.date.today().isoformat()
    os.makedirs("out", exist_ok=True)
    for p in paths:
        with open(p, "rb") as fh:
            supplier, ctype, parts, quote_by, valid_from, version, errors, notes = process(p, fh.read(), today)
        fuels = "+".join(f for f, _, _ in parts)
        print(f"{os.path.basename(p)}: {supplier} {fuels} {ctype}, quote by {quote_by}, {'; '.join(notes)}")
        if errors:
            print("  ERRORS:", "; ".join(errors))
            continue
        for b in all_books(supplier, ctype, parts, quote_by, valid_from, version, os.path.basename(p)):
            path = os.path.join("out", book_file_name(b))
            with open(path, "w") as fh:
                json.dump(b, fh, separators=(",", ":"))
            print(f"  {path}: {b['meta']['rows']} rows, {os.path.getsize(path) // 1024} KB")


def run_hubspot():
    if not TOKEN and not PAK:
        sys.exit("Set HUBSPOT_PERSONAL_ACCESS_KEY (or HUBSPOT_PRICEBOOK_TOKEN)")
    print("=" * 70)
    print("DRY RUN - nothing will be written" if DRY_RUN else "LIVE RUN - price books WILL be published")
    print("=" * 70)
    today = dt.date.today().isoformat()
    load_supplier_codes()
    if not DRY_RUN:
        ensure_table()
    ids = {k: folder_id(v, create=not DRY_RUN) for k, v in FOLDERS.items()}
    if not ids["incoming"]:
        print(f"No folder {FOLDERS['incoming']} yet - nothing to load")
        return
    files = incoming_files(ids["incoming"])
    print(f"{len(files)} file(s) waiting in {FOLDERS['incoming']}")
    for f in files:
        name = f"{f['name']}.{f['extension']}" if f.get("extension") and not f["name"].lower().endswith(f".{f['extension'].lower()}") else f["name"]
        label = f"{name} ({f['id']})"
        try:
            supplier, ctype, parts, quote_by, valid_from, version, errors, notes = process(name, download(f), today)
        except Exception as e:  # unreadable file: report it, move it aside, carry on
            print(f"  {label}: FAILED - {e}")
            if not DRY_RUN:
                move(f, ids["failed"])
            continue
        if errors:
            print(f"  {label}: FAILED checks - {'; '.join(errors)}")
            if not DRY_RUN:
                move(f, ids["failed"])
            continue
        books = all_books(supplier, ctype, parts, quote_by, valid_from, version, name)
        fuels = "+".join(f for f, _, _ in parts)
        print(f"  {label}: {supplier} {fuels} {ctype}, quote by {quote_by}, {len(books)} region book(s), {'; '.join(notes)}")
        if DRY_RUN:
            continue
        uploaded = [upload_book(b, ids["live"]) for b in books]
        replaced = write_index(books, uploaded, label, "; ".join(notes))
        move(f, ids["processed"])
        print(f"    published {len(uploaded)} book(s), superseded {replaced}")
    if DRY_RUN:
        print("\nDRY RUN complete. Run with DRY_RUN=false to publish.")


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--local":
        run_local(sys.argv[2:])
    else:
        run_hubspot()
