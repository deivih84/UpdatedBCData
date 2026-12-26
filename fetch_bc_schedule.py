#!/usr/bin/env python3
"""
fetch_bc_schedule.py
Fetches Battle Cats EN gacha schedule directly from Ponos servers.
No Discord dependency. Updates gachas_eventos_actualizados_en1.json.

Auth flow (reverse-engineered from PackPack bot):
  1. Create anonymous BC account via nyanko-backups
  2. Get password via nyanko-auth
  3. Get JWT token via nyanko-auth
  4. Fetch gatya.tsv via nyanko-events with JWT

Gacha names and characteristics are extracted directly from the TSV — no manual
ID mapping required. The TSV embeds a name string at position +14 (width-15 entry)
also at +14 for width-17 event capsule entries; the last two fields are extra text.
"""

import argparse
import hashlib
import hmac
import json
import re
import secrets
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import requests
except ImportError:
    sys.exit("Missing dependency: pip install requests")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
USER_AGENT = "Dalvik/2.1.0 (Linux; U; Android 13; XQ-BC52 Build/61.2.A.0.447)"

ACCOUNT_URL  = "https://nyanko-backups.ponosgames.com/?action=createAccount&referenceId={ref}"
PASSWORD_URL = "https://nyanko-auth.ponosgames.com/v1/users"
JWT_URL      = "https://nyanko-auth.ponosgames.com/v1/tokens"
GATYA_URL    = "https://nyanko-events.ponosgames.com/battlecatsen_production/gatya.tsv?jwt={token}"

SCRIPT_DIR    = Path(__file__).parent
GACHAS_FILE   = SCRIPT_DIR / "all_gachas_en.json"
OUTPUT_FILE   = SCRIPT_DIR / "gachas_eventos_actualizados_en1.json"
STATE_FILE    = SCRIPT_DIR / ".bc_state.json"
ID_CACHE_FILE = SCRIPT_DIR / "gacha_id_cache.json"

# How many days into the past/future to include in output
WINDOW_PAST_DAYS   = 30
WINDOW_FUTURE_DAYS = 180

# Entries ending further than this many days ahead are "permanent" capsules.
MAX_END_DAYS = 730  # 2 years
RENEWABLE_CAPSULE_FAMILIES = {"Platinum Capsules", "Legend Capsules"}

# additionalMask bit flags (from BC source)
# Correspondence: G=Guaranteed | L=Lucky Ticket per roll | S=Step Up
#                 P=Platinum Shard | 5=5 Capsules | GR=Grandon | N=Neneko | R=Reinforcement
MASK_STEP_UP = 4          # S — rolling cost changes per step
MASK_LUCKY   = 4096       # L — each roll costs a Lucky Ticket
MASK_SHARD   = 16384      # P — Platinum Shard pool
MASK_CAPSULE = 32768      # 5 — 5 Capsules per roll

# ---------------------------------------------------------------------------
# Nyanko auth helpers
# ---------------------------------------------------------------------------

def _nyanko_sig(account_code, body):
    """
    Nyanko-Signature header value.
    Format: random64hex + HMAC-SHA256((accountCode+random64hex), body).hexdigest()
    """
    rand = secrets.token_hex(32)          # 64 hex chars
    key  = (account_code + rand).encode()
    sig  = hmac.new(key, body.encode(), hashlib.sha256).hexdigest()
    return rand + sig


def _auth_headers(account_code, body):
    return {
        "Nyanko-Signature":           _nyanko_sig(account_code, body),
        "Nyanko-Signature-Version":   "1",
        "Nyanko-Signature-Algorithm": "HMACSHA256",
        "Content-Type":               "application/json",
        "Nyanko-Timestamp":           str(int(time.time() * 1000)),
        "User-Agent":                 USER_AGENT,
        "Connection":                 "Keep-Alive",
        "Accept-Encoding":            "gzip",
    }


def _post(url, account_code, payload):
    body = json.dumps(payload, separators=(",", ":"))
    r = requests.post(url, data=body, headers=_auth_headers(account_code, body), timeout=30)
    r.raise_for_status()
    return r.json()

# ---------------------------------------------------------------------------
# Account / JWT management
# ---------------------------------------------------------------------------

def _load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def _save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _create_account():
    """Create an anonymous BC account and get password. Returns state dict."""
    ref = uuid.uuid4().hex
    r = requests.get(ACCOUNT_URL.format(ref=ref), headers={"User-Agent": USER_AGENT}, timeout=30)
    r.raise_for_status()
    data = r.json()
    if not data.get("success"):
        raise RuntimeError(f"Account creation failed: {data}")

    code = data["accountId"]
    print(f"  Created account: {code}")

    result = _post(PASSWORD_URL, code, {
        "accountCode":      code,
        "accountCreatedAt": str(int(time.time())),
        "nonce":            secrets.token_hex(32),
    })
    payload = result["payload"]

    return {
        "account_code":  code,
        "password":      payload["password"],
        "refresh_token": payload["passwordRefreshToken"],
        "jwt_token":     None,
        "jwt_ts":        0,
    }


def _get_jwt(state):
    """Return a valid JWT token, refreshing if needed (tokens last 12h)."""
    age = time.time() - state.get("jwt_ts", 0)
    if state.get("jwt_token") and age < 11 * 3600:
        return state["jwt_token"]

    result = _post(JWT_URL, state["account_code"], {
        "accountCode": state["account_code"],
        "clientInfo": {
            "client": {"countryCode": "ja", "version": "999999"},
            "device": {"model": "XQ-BC52"},
            "os":     {"type": "android", "version": "Android 13"},
        },
        "nonce":    secrets.token_hex(32),
        "password": state["password"],
    })
    token = result["payload"]["token"]
    state["jwt_token"] = token
    state["jwt_ts"]    = time.time()
    _save_state(state)
    print("  JWT token refreshed")
    return token


def get_auth_token():
    """Load or create account state and return a valid JWT token."""
    state = _load_state()
    if not state.get("account_code"):
        print("Creating new anonymous BC account...")
        state = _create_account()
        _save_state(state)
    return _get_jwt(state)

# ---------------------------------------------------------------------------
# TSV fetching
# ---------------------------------------------------------------------------

def fetch_gatya_tsv(jwt, *, region='en'):
    if region not in ('en', 'jp'):
        raise ValueError('Unsupported schedule region')
    endpoint = GATYA_URL if region == 'en' else GATYA_URL.replace('battlecatsen_production', 'battlecats_production')
    url = endpoint.format(token=jwt)
    r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=30)
    r.raise_for_status()
    # Force UTF-8 — Ponos servers serve UTF-8 but requests may autodetect Latin-1
    return r.content.decode("utf-8")

# ---------------------------------------------------------------------------
# TSV parsing  (mirrors GachaSchedule.java + EventDateSet.java logic)
# ---------------------------------------------------------------------------
# gatya.tsv column layout (per line):
#   [0] startDate  YYYYMMDD (int)
#   [1] startTime  HHMM     (int)
#   [2] endDate    YYYYMMDD (int)  — if endTime==0, actual end = endDate - 1 day
#   [3] endTime    HHMM     (int)
#   [4] minVersion
#   [5] maxVersion
#   [6] entryType  0 = normal gacha with sections
#   [7] sectionCount
#   [8+] section data (variable length)
#   ...  gachaType, categoryCount, then categoryCount×(15 or 17) fields
#
# Per-entry layout (width=15, gacha_type != 4):
#   +0  gachaID
#   +1  requiredCatFruit
#   +2  addition
#   +3  additionalMask
#   +4..+13 five interleaved (chance, guarantee) pairs
#   +14 name string (may include flavor text after ',' or '★')
#
# Type 0 = NORMAL (N), type 4 = EXTRA/event (E), other types = RARE (R).
# Per-entry layout (width=17, type 4): same +0..+14, then two extra text fields.
# IDs belong to their type: E55 and R55 are unrelated capsule sets.
# ---------------------------------------------------------------------------

def _bc_date(v):
    """Convert YYYYMMDD integer to 'YYYY-MM-DD' string, or None if invalid."""
    if v <= 0:
        return None
    y, rest = divmod(v, 10000)
    m, d    = divmod(rest, 100)
    if not (2000 <= y <= 2050 and 1 <= m <= 12 and 1 <= d <= 31):
        return None
    return f"{y:04d}-{m:02d}-{d:02d}"


def _clean_tsv_name(raw):
    """
    Extract the clean gacha name from a TSV name field.
    TSV names often contain flavor text after ',' or '★', e.g.:
      'The Almighties, supreme beings of Catkind! ★ Tap banner for info!'
    Returns just 'The Almighties'.
    Strips surrounding quotes and whitespace.
    Also returns the full normalized string (before cutting) for alias matching.
    """
    name = raw.strip().strip('"').strip()
    full = name  # Keep full version for alias matching
    name = name.lstrip("★ ")
    # Cut off flavor text at first comma or star
    name = re.split(r'\s*[,★]\s*', name, maxsplit=1)[0].strip()
    return name, full


def _extract_gacha_entries(cols):
    """
    Navigate the variable-length section structure to extract gacha entries.

    Returns list of dicts:
      {
        gacha_id      : int,
        gacha_type    : int,   # 0=N, 4=E, other=R
        tsv_name      : str,   # clean name from TSV field +14
        is_legend     : bool,  # legacy flag; TSV has no Legend-specific type
        guaranteed_uber: bool, # rarityGuarantees[2] > 0
        step_up       : bool,  # additionalMask & MASK_STEP_UP
        lucky_ticket  : bool,  # additionalMask & MASK_LUCKY
      }
    """
    entries = []
    try:
        if int(cols[6]) != 0:           # only handle type-0 entries
            return entries

        section_count = int(cols[7])
        idx = 8

        for _ in range(section_count):
            day_set_count = int(cols[idx]); idx += 1
            idx += day_set_count * 4        # each EventDateSet = 4 ints

            day_count = int(cols[idx]); idx += 1
            idx += day_count                # one int per day

            idx += 1                        # weekday bitmask

            time_count = int(cols[idx]); idx += 1
            idx += time_count * 2           # each EventTimeSection = 2 ints

        gacha_type     = int(cols[idx]); idx += 1
        category_count = int(cols[idx]); idx += 1

        entry_width = 17 if gacha_type == 4 else 15
        uber_guarantee_off = 11
        name_off = 14

        for _ in range(category_count):
            if idx + entry_width > len(cols):
                break

            gacha_id = int(cols[idx])
            if gacha_id in (-1, 0):
                idx += entry_width
                continue

            additional_mask  = int(cols[idx + 3])
            uber_guarantee   = int(cols[idx + uber_guarantee_off]) if (idx + uber_guarantee_off) < len(cols) else 0
            rare_chance       = int(cols[idx + 6])
            super_chance      = int(cols[idx + 8])
            uber_chance       = int(cols[idx + 10])
            legend_chance     = int(cols[idx + 12])
            raw_name          = cols[idx + name_off] if (idx + name_off) < len(cols) else ""
            tsv_name, tsv_full = _clean_tsv_name(raw_name)

            entries.append({
                "gacha_id":        gacha_id,
                "gacha_type":      gacha_type,
                "tsv_name":        tsv_name,
                "tsv_full":        tsv_full,
                # Retain the legacy field without inferring a Legend type from E.
                "is_legend":       False,
                # Event capsules use this slot for item guarantees.
                "guaranteed_uber": gacha_type != 4 and uber_guarantee > 0,
                "step_up":         bool(additional_mask & MASK_STEP_UP),
                "lucky_ticket":    bool(additional_mask & MASK_LUCKY),
                "platinum_shard":  bool(additional_mask & MASK_SHARD),
                "capsule_5":       bool(additional_mask & MASK_CAPSULE),
                "rare_chance":     rare_chance,
                "super_chance":    super_chance,
                "uber_chance":     uber_chance,
                "legend_chance":   legend_chance,
            })
            idx += entry_width

    except (ValueError, IndexError):
        pass
    return entries


def parse_gatya_tsv(content):
    """
    Parse gatya.tsv content.
    Returns list of dicts: {start_date, end_date, entries}.
    Only entries within the configured time window are returned.
    Each 'entries' element is a list of gacha entry dicts from _extract_gacha_entries.
    """
    today         = datetime.now(timezone.utc).date()
    cutoff_past   = today - timedelta(days=WINDOW_PAST_DAYS)
    cutoff_future = today + timedelta(days=WINDOW_FUTURE_DAYS)

    rows = []
    for line in content.splitlines():
        line = line.strip()
        if not line:
            continue
        cols = line.split("\t")
        if len(cols) < 8:
            continue
        try:
            start_date = _bc_date(int(cols[0]))
            end_raw    = int(cols[2])
            end_time   = int(cols[3])

            if end_time == 0:
                dt       = datetime.strptime(str(end_raw), "%Y%m%d") - timedelta(days=1)
                end_date = dt.strftime("%Y-%m-%d")
            else:
                end_date = _bc_date(end_raw)

            if not start_date or not end_date:
                continue

            start_d = datetime.strptime(start_date, "%Y-%m-%d").date()
            end_d   = datetime.strptime(end_date,   "%Y-%m-%d").date()

            # Skip entries outside the schedule window (but keep permanent ones)
            is_permanent = (end_d - today).days > MAX_END_DAYS
            if not is_permanent and (end_d < cutoff_past or start_d > cutoff_future):
                continue
            gacha_entries = _extract_gacha_entries(cols)
            if gacha_entries:
                rows.append({
                    "start_date":   start_date,
                    "end_date":     end_date,
                    "entries":      gacha_entries,
                    "is_permanent": is_permanent,
                })

        except (ValueError, IndexError):
            continue

    return rows

# ---------------------------------------------------------------------------
# Name lookup DBs
# ---------------------------------------------------------------------------

def _load_name_dbs(catalog_path=None, cache_path=None):
    """
    Returns:
      by_id    {R ID or (N/E type, ID) -> canonical_name}; numeric cache IDs are R only
      alias_db {alias_lower  -> canonical_name}  — from all_gachas_en.json aliases
    """
    alias_db = {}
    by_id    = {}

    catalog_path = catalog_path or GACHAS_FILE
    cache_path = cache_path or ID_CACHE_FILE
    if catalog_path.exists():
        data = json.loads(catalog_path.read_text(encoding="utf-8"))
        for g in data.get("gachas", []):
            canonical = g["nombre"]
            alias_db[canonical.lower()] = canonical
            for alias in g.get("aliases", []):
                if alias.lower() not in AMBIGUOUS_CAPSULE_NAMES:
                    alias_db[alias.lower()] = canonical
            if "gacha_id" in g:
                category = g.get("gacha_type", 1)
                key = (category, int(g["gacha_id"])) if category in (0, 4) else int(g["gacha_id"])
                by_id[key] = canonical

    # gacha_id_cache.json takes priority over manual entries
    if cache_path.exists():
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
            for id_str, name in cache.items():
                canonical = alias_db.get(name.lower(), name)
                by_id[int(id_str)] = canonical
        except Exception:
            pass

    return by_id, alias_db


FESTIVAL_RATE_SIGNATURES = {
    "Superfest": (2500, 1000, 30),
    "Uberfest": (2600, 900, 30),
    "Epicfest": (2600, 900, 30),
}
SPECIAL_FESTIVAL_TEXT = "special capsules featuring powerful limited units"
SHARED_CAPSULE_HEADLINES = {"13.5 year celebration: ultra selection!"}
AMBIGUOUS_CAPSULE_NAMES = {"limited capsules"} | SHARED_CAPSULE_HEADLINES
HIDDEN_EN_CAPSULE_NAMES = {"cats eye capsules", "cat's eye capsules", "catseye capsules", "special capsules", "catfruit capsules"}


def _festival_rate_matches(name, entry):
    """Return whether a festival candidate matches the rates published by Ponos."""
    expected = FESTIVAL_RATE_SIGNATURES.get(name)
    if expected is None:
        return True
    actual = (
        entry.get("super_chance"),
        entry.get("uber_chance"),
        entry.get("legend_chance"),
    )
    return actual == expected


def _resolve_gacha_name(entry, by_id, alias_db, *, region="en"):
    """Resolve by capsule type/ID before using specific names and descriptions."""
    def valid(candidate):
        return candidate if candidate and _festival_rate_matches(candidate, entry) else None

    category = entry.get("gacha_type", 1)
    key = (category, entry["gacha_id"]) if category in (0, 4) else entry["gacha_id"]
    canonical = by_id.get(key) if region == "jp" else valid(by_id.get(key))
    if region == 'jp':
        # Japanese announcements are often promotional sentences shared by pools.
        # Publish only verified, region-scoped catalogue names (including Unicode).
        return canonical or alias_db.get(entry.get('tsv_full', '').lower())
    # PONOS explicitly names these item pools in the description; their common
    # heading 'Limited Capsules' must not identify an event with cat units.
    full_lower = entry.get("tsv_full", "").lower()
    if canonical is None and category == 0:
        if "catseyes" in full_lower:
            canonical = "Cats Eye Capsules"
        elif "catfruit" in full_lower:
            canonical = "Catfruit Capsules"
    if canonical is None and (full_lower in AMBIGUOUS_CAPSULE_NAMES
                              or entry.get("tsv_name", "").lower() in SHARED_CAPSULE_HEADLINES):
        return None

    if canonical is None:
        tsv_full = entry.get("tsv_full", "")
        if tsv_full and tsv_full.lower() not in AMBIGUOUS_CAPSULE_NAMES:
            canonical = valid(alias_db.get(tsv_full.lower()))

    if canonical is None:
        tsv_name = entry.get("tsv_name", "")
        if tsv_name and tsv_name.lower() not in AMBIGUOUS_CAPSULE_NAMES:
            canonical = valid(alias_db.get(tsv_name.lower()))

    if canonical is None:
        tsv_full_lower = entry.get("tsv_full", "").lower()
        if tsv_full_lower:
            best_match_len = 0
            for alias_lower, candidate in alias_db.items():
                if len(alias_lower) < 8 or alias_lower in AMBIGUOUS_CAPSULE_NAMES:
                    continue
                if (tsv_full_lower.startswith(alias_lower)
                        or alias_lower.startswith(tsv_full_lower)
                        or alias_lower in tsv_full_lower
                        or tsv_full_lower in alias_lower):
                    candidate = valid(candidate)
                    if candidate and len(alias_lower) > best_match_len:
                        best_match_len = len(alias_lower)
                        canonical = candidate

    tsv_full_lower = entry.get("tsv_full", "").lower()
    if (canonical is None
            and SPECIAL_FESTIVAL_TEXT in tsv_full_lower
            and _festival_rate_matches("Superfest", entry)):
        canonical = "Superfest"

    if canonical is None:
        canonical = entry.get("tsv_name") or None

    return canonical if canonical and _is_valid_name(canonical) else None


def _is_valid_name(name):
    """Return False if name is empty, too short, garbled, or a sentence fragment."""
    if not name or len(name) < 2:
        return False
    if name.lower() in AMBIGUOUS_CAPSULE_NAMES:
        return False
    # Reject if more than 30% of chars are non-ASCII (garbled encoding)
    non_ascii = sum(1 for c in name if ord(c) > 127)
    if non_ascii / len(name) >= 0.3:
        return False
    # Reject mid-sentence fragments (start with lowercase = comma-split artifact)
    if name[0].islower():
        return False
    return True

# ---------------------------------------------------------------------------
# Characteristics builder
# ---------------------------------------------------------------------------

def _build_characteristics(entry):
    """
    Return a list of characteristic strings for a gacha entry dict.

    Includes BOTH the legacy single-letter/short codes used by older app versions
    AND human-readable strings used by the current app version.
    Correspondence (old → new):
      G  → Guaranteed          (guaranteed uber on a set roll cycle)
      L  → Lucky Ticket        (each roll costs a Lucky Ticket)
      S  → Step-Up             (rolling cost changes per step)
      P  → Platinum Shard      (Platinum Shard pool)
      5  → 5 Capsules          (5 capsules per roll)
      Legend Rare              (legacy caller-supplied flag, not TSV type 4)
      GR / N / R               (Grandon/Neneko/Reinforcement — not derivable from TSV bits)
    """
    chars = []
    if entry.get("is_legend"):
        chars.append("Legend Rare")          # no old letter code for this
    if entry.get("guaranteed_uber"):
        chars.extend(["G", "Guaranteed"])
    if entry.get("lucky_ticket"):
        chars.extend(["L", "Lucky Ticket"])
    if entry.get("step_up"):
        chars.extend(["S", "Step-Up"])
    if entry.get("platinum_shard"):
        chars.extend(["P", "Platinum Shard"])
    if entry.get("capsule_5"):
        chars.extend(["5", "5 Capsules"])
    return chars

# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------

def _snake(name):
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    if not slug or any(ord(char) > 127 for char in name):
        return (slug or 'gacha') + '_' + hashlib.sha256(name.encode('utf-8')).hexdigest()[:12]
    return slug


def _build_entry(name, start, end, characteristics):
    return {
        "id":              f"{_snake(name)}_{start}",
        "nombre":          name,
        "fecha_inicio":    start,
        "fecha_fin":       end,
        "caracteristicas": characteristics,
    }


def _regular_periods(entries):
    """Later rows with the same end date supersede earlier roll conditions."""
    campaigns = {}
    for entry in entries:
        key = (entry["nombre"], entry["fecha_fin"])
        starts = campaigns.setdefault(key, {})
        starts.setdefault(entry["fecha_inicio"], set()).update(entry["caracteristicas"])

    periods = []
    for (name, end), starts in campaigns.items():
        previous = None
        for start, flags in sorted(starts.items()):
            if previous is not None:
                if previous["caracteristicas"] == sorted(flags):
                    continue
                # As elsewhere in the calendar, a daytime changeover is
                # the end date of one period and the start of the next.
                previous["fecha_fin"] = start
            previous = _build_entry(name, start, end, sorted(flags))
            periods.append(previous)
    return periods


def _renewable_capsule_family(name, region):
    # This is the catalogue's exact regional variant format, not fuzzy matching.
    variant = re.fullmatch(rf"(.+) \({region.upper()} #\d+\)", name)
    family = variant.group(1) if variant else name
    return family if family in RENEWABLE_CAPSULE_FAMILIES else None


def _deduplicate_permanent_capsules(entries, *, region="en", today=None):
    """Retire old ticket pools at their successor's start, keeping future pools."""
    today = (today or datetime.now(timezone.utc).date()).isoformat()
    groups = {}
    for entry in entries:
        name = entry["nombre"]
        key = _renewable_capsule_family(name, region) or name
        groups.setdefault(key, []).append(entry)

    result = []
    for family, group in groups.items():
        if family not in RENEWABLE_CAPSULE_FAMILIES:
            latest = max(group, key=lambda g: g["fecha_inicio"])
            chars = sorted({char for g in group for char in g["caracteristicas"]})
            result.append(latest | {"caracteristicas": chars})
            continue

        starts = sorted({g["fecha_inicio"] for g in group})
        successors = dict(zip(starts, starts[1:]))
        periods = {}
        for g in group:
            successor = successors.get(g["fecha_inicio"])
            if successor and successor <= today:
                continue
            end = g["fecha_fin"]
            if successor:
                previous_day = datetime.strptime(successor, "%Y-%m-%d") - timedelta(days=1)
                end = min(end, previous_day.strftime("%Y-%m-%d"))
            if end < today:
                continue
            # Merge repeated rows only within the same pool period. Old pool
            # characteristics must not leak into the replacement's campaign.
            key = (g["nombre"], g["fecha_inicio"])
            if key not in periods:
                periods[key] = g | {"fecha_fin": end, "caracteristicas": []}
            periods[key]["fecha_fin"] = max(periods[key]["fecha_fin"], end)
            periods[key]["caracteristicas"] = sorted(
                set(periods[key]["caracteristicas"]) | set(g["caracteristicas"]))
        result.extend(periods.values())
    return result

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(description='Update the EN/JP capsule calendar')
    parser.add_argument('--region', choices=('en', 'jp'), default='en')
    parser.add_argument('--repo', type=Path, default=SCRIPT_DIR)
    parser.add_argument('--tsv', type=Path)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)
    region = args.region
    catalog_path = args.repo / f'all_gachas_{region}.json'
    cache_path = args.repo / ('gacha_id_cache' + ('_jp' if region == 'jp' else '') + '.json')
    output_path = args.repo / f'gachas_eventos_actualizados_{region}1.json'
    if not catalog_path.is_file():
        raise ValueError('Synchronize the regional catalogue before updating its calendar')
    from bc_schedule_sources import download_schedule
    print(f'Fetching {region.upper()} gatya.tsv...')
    if args.tsv:
        tsv = args.tsv.read_text(encoding='utf-8-sig')
        source = {'url': 'saved gatya.tsv'}
    else:
        direct = None if args.dry_run else lambda: fetch_gatya_tsv(get_auth_token(), region=region)
        tsv, source = download_schedule('gatya.tsv', direct, region=region)
    print('  Source: ' + source['url'])
    rows = parse_gatya_tsv(tsv)
    print(f"  Parsed {len(rows)} TSV rows with gacha entries")

    # 3. Load name lookup DBs
    if not rows:
        raise ValueError("No capsule rows; previous calendar retained")
    by_id, alias_db = _load_name_dbs(catalog_path, cache_path)

    # 4. Build gacha list — one output entry per (name, end_date) per TSV row
    #    Each TSV row can have multiple gacha entries (e.g. three Uber Fest banners).
    #    We emit one output record per distinct name per row.
    gachas     = []   # regular (time-limited) banners
    permanents = []   # always-available capsules (Legend/Platinum Caps etc.)

    for row in rows:
        seen_names = set()
        for entry in row['entries']:
            if region == 'jp' and entry.get('gacha_type') in (2, 3):
                # First-purchase offers are conditional, not public event campaigns.
                continue
            canonical = _resolve_gacha_name(entry, by_id, alias_db, region=region)
            if canonical is None:
                continue
            if region == 'en' and canonical.casefold() in HIDDEN_EN_CAPSULE_NAMES:
                continue

            if canonical in seen_names:
                continue
            seen_names.add(canonical)

            characteristics = _build_characteristics(entry)
            target = permanents if (row.get("is_permanent")
                                    or _renewable_capsule_family(canonical, region)) else gachas
            target.append(_build_entry(canonical, row["start_date"], row["end_date"], characteristics))

    best = _regular_periods(gachas)

    # Secondary dedup: drop exact id duplicates
    seen_ids, unique = set(), []
    for g in sorted(best, key=lambda x: x["fecha_inicio"]):
        if g["id"] not in seen_ids:
            seen_ids.add(g["id"])
            unique.append(g)

    # 5b. Platinum/Legend pool variants replace their family when they start.
    permanents = _deduplicate_permanent_capsules(permanents, region=region)

    # Append permanents at end, sorted by name descending (Platinum before Legend)
    for g in sorted(permanents, key=lambda x: x["nombre"], reverse=True):
        if g["id"] not in seen_ids:
            seen_ids.add(g["id"])
            unique.append(g)

    # 6. Preserve existing eventos section
    existing = {"gachas": [], "eventos": [], "ultima_actualizacion": ""}
    if output_path.exists():
        try:
            existing = json.loads(output_path.read_text(encoding="utf-8"))
        except Exception:
            pass

    output = {
        "gachas":               unique,
        "eventos":              existing.get("eventos", []),
        "ultima_actualizacion": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }

    if not unique:
        raise ValueError('No recognized capsules; previous calendar retained')
    if args.dry_run:
        print(f'DRY RUN: {len(unique)} recognized capsules; no files written')
        return
    if unique == existing.get('gachas', []):
        output['ultima_actualizacion'] = existing.get('ultima_actualizacion', output['ultima_actualizacion'])
    output_path.write_text(
        json.dumps(output, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )
    print(f"Updated {output_path.name}: {len(unique)} gachas written")

    # 7. Show summary
    print("\nGacha schedule:")
    for g in unique:
        chars = f"  [{', '.join(g['caracteristicas'])}]" if g["caracteristicas"] else ""
        line = f"  {g['fecha_inicio']} -> {g['fecha_fin']}  {g['nombre']}{chars}"
        print(line.encode("ascii", errors="replace").decode("ascii"))


if __name__ == "__main__":
    if sys.stdout.encoding and sys.stdout.encoding.lower() not in ('utf-8', 'utf8'):
        sys.stdout.reconfigure(encoding='utf-8')
    try:
        main()
    except (requests.RequestException, ValueError, OSError) as error:
        print('ERROR: ' + (type(error).__name__ if isinstance(error, requests.RequestException) else str(error)))
        raise SystemExit(1)
