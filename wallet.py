"""Wallet balance and its value in fiat, for the miner address set in the config.

Two public sources, both read-only and without login:
- the pool's address endpoint (default: HeroMiners, `<pool_api>/stats_address?address=...`) for the balance
  that is still on the pool and what it has paid out so far, plus `<pool_api>/stats` for the coin's unit
  (`config.coinUnits`) and symbol;
- a block explorer for the coins in the wallet itself, on the chain (default: pearlchain.live,
  `<chain_api>/address/<address>`, balance in base units of 1e8 - checked against the official explorer, which
  shows the same value for the same address). The pool only knows what it still owes and what it paid out; what
  the wallet holds now is on the chain. An empty chain_api switches this source off;
- CoinGecko `simple/price` for the current EUR and USD price of the coin (`coingecko_id`).

Rules this module keeps:
- Nothing is guessed and nothing is filled with 0. A source that does not answer leaves its fields None and
  names the reason as an i18n key; the last good value is kept with its own timestamp, so the reader can see
  how old it is.
- The address goes to the pool and to the chain explorer, nowhere else. CoinGecko gets the coin id only.
- Fetches run in a background thread with a cache window (CACHE_S); the request path only reads the cache, so a
  slow pool or price API can never delay /api/all.
- The address itself is never part of the status payload: the dashboard shows the masked form only.

Stdlib only.
"""
import json
import re
import threading
import time
import urllib.parse
import urllib.request

DEFAULTS = {"enabled": False, "address": "", "pool_api": "https://pearl.herominers.com/api",
            "chain_api": "https://pearlchain.live/api/explorer", "coingecko_id": "pearl-2"}
CHAIN_UNITS = 1e8      # explorer balances are in base units; 50227426 = 0.50227426 PEARL on the official explorer
CACHE_S = 300          # one fetch per source every 5 minutes is enough for a balance and a price
TIMEOUT_S = 8
UA = "cluster-dashboard"                          # generic client name, no contact details
ADDRESS_RE = re.compile(r"^[A-Za-z0-9_.:+-]{10,200}$")
COIN_ID_RE = re.compile(r"^[a-z0-9-]{1,80}$")

_LOCK = threading.Lock()
_STATE = {"at": 0.0, "busy": False, "key": None, "data": None}


def validate(block):
    """Normalise a wallet block from the config page or an import. Returns (cfg, error_keys).
    An empty address is a valid value (feature off), not an error."""
    out = dict(DEFAULTS)
    errs = []
    block = block if isinstance(block, dict) else {}
    out["enabled"] = bool(block.get("enabled", False))
    addr = str(block.get("address") or "").strip()
    if addr and not ADDRESS_RE.match(addr):
        errs.append("srv.wallet_address_invalid")
    out["address"] = addr
    api = str(block.get("pool_api") or DEFAULTS["pool_api"]).strip().rstrip("/")
    u = urllib.parse.urlparse(api)
    if u.scheme != "https" or not u.netloc:
        errs.append("srv.wallet_pool_invalid")
    out["pool_api"] = api
    chain = str(block.get("chain_api", DEFAULTS["chain_api"]) or "").strip().rstrip("/")
    if chain:
        cu = urllib.parse.urlparse(chain)
        if cu.scheme != "https" or not cu.netloc:
            errs.append("srv.wallet_chain_invalid")
    out["chain_api"] = chain                       # empty = no chain source, a valid choice
    cid = str(block.get("coingecko_id") or DEFAULTS["coingecko_id"]).strip().lower()
    if not COIN_ID_RE.match(cid):
        errs.append("srv.wallet_coin_invalid")
    out["coingecko_id"] = cid
    if out["enabled"] and not addr:
        out["enabled"] = False                     # nothing to read without an address
    return out, errs


def mask(addr):
    """Short form for the UI: first 6 and last 4 characters."""
    addr = str(addr or "")
    return addr if len(addr) <= 12 else f"{addr[:6]}…{addr[-4:]}"


def _get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _num(v):
    """A number from an API field that may be an int, a float or a numeric string. None otherwise."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return None


def parse_pool(stats, addr_stats):
    """Balance and paid amount in coins from the pool's two answers. Returns (dict, error_key)."""
    cfg = (stats or {}).get("config") or {}
    units = _num(cfg.get("coinUnits"))
    if not units or units <= 0:
        return None, "wallet.no_units"
    if not isinstance(addr_stats, dict):
        return None, "wallet.pool_failed"
    if addr_stats.get("error"):
        # the pool's own words for a wrong or unknown address ("Invalid address", "Not found")
        return None, "wallet.pool_error"
    s = addr_stats.get("stats") or {}
    bal, paid = _num(s.get("balance")), _num(s.get("paid"))
    if bal is None and paid is None:
        return None, "wallet.pool_empty"
    return {"balance": bal / units if bal is not None else None,
            "paid": paid / units if paid is not None else None,
            "symbol": str(cfg.get("symbol") or "")[:12] or None}, None


def parse_chain(answer, address):
    """Coins in the wallet on the chain. Returns (dict, error_key). The answer must be about this address:
    an explorer that redirects or answers for another one is not taken."""
    if not isinstance(answer, dict) or answer.get("error"):
        return None, "wallet.chain_failed"
    if str(answer.get("address") or "") != address:
        return None, "wallet.chain_failed"
    bal = _num(answer.get("balance"))
    if bal is None:
        return None, "wallet.chain_failed"
    return {"chain": bal / CHAIN_UNITS, "chain_tx": _num(answer.get("txCount"))}, None


def parse_price(answer, coin_id):
    """EUR and USD price from CoinGecko simple/price. Returns (dict, error_key)."""
    row = (answer or {}).get(coin_id) if isinstance(answer, dict) else None
    if not isinstance(row, dict):
        return None, "wallet.price_failed"
    eur, usd = _num(row.get("eur")), _num(row.get("usd"))
    if eur is None and usd is None:
        return None, "wallet.price_failed"
    return {"eur": eur, "usd": usd, "price_at": _num(row.get("last_updated_at"))}, None


def fetch(cfg, get=_get_json):
    """One fetch of both sources. Each source fails on its own: a dead price API keeps the balance."""
    out = {"at": time.time(), "balance": None, "paid": None, "symbol": None, "eur": None, "usd": None,
           "price_at": None, "chain": None, "chain_tx": None, "errors": []}
    try:
        stats = get(f'{cfg["pool_api"]}/stats')
        addr = get(f'{cfg["pool_api"]}/stats_address?' + urllib.parse.urlencode(
            {"address": cfg["address"], "longpoll": "false"}))
        pool, err = parse_pool(stats, addr)
        if pool:
            out.update(pool)
        if err:
            out["errors"].append(err)
    except Exception as ex:
        out["errors"].append("wallet.pool_failed")
        out["pool_note"] = f"{type(ex).__name__}"[:60]
    if cfg.get("chain_api"):
        try:
            ans = get(f'{cfg["chain_api"]}/address/' + urllib.parse.quote(cfg["address"], safe="")
                      + "?page=0&pageSize=1")
            chain, err = parse_chain(ans, cfg["address"])
            if chain:
                out.update(chain)
            if err:
                out["errors"].append(err)
        except Exception as ex:
            out["errors"].append("wallet.chain_failed")
            out["chain_note"] = f"{type(ex).__name__}"[:60]
    try:
        q = urllib.parse.urlencode({"ids": cfg["coingecko_id"], "vs_currencies": "eur,usd",
                                    "include_last_updated_at": "true"})
        price, err = parse_price(get("https://api.coingecko.com/api/v3/simple/price?" + q), cfg["coingecko_id"])
        if price:
            out.update(price)
        if err:
            out["errors"].append(err)
    except Exception as ex:
        out["errors"].append("wallet.price_failed")
        out["price_note"] = f"{type(ex).__name__}"[:60]
    return out


def _merge(prev, new):
    """Keep the last good value of each source when the new fetch failed for it, with its own age."""
    if not prev:
        new = dict(new)
        new["pool_at"] = new["at"] if new.get("balance") is not None or new.get("paid") is not None else None
        new["chain_at"] = new["at"] if new.get("chain") is not None else None
        return new
    merged = dict(new)
    # Per field, not per answer: a pool answer with "paid" but without "balance" kept nothing before, and the
    # total went to "–" with no reason. The balance keeps its own age (pool_at of the answer that carried it).
    if new.get("balance") is None and prev.get("balance") is not None:
        merged["balance"] = prev.get("balance")
        merged["pool_at"] = prev.get("pool_at", prev.get("at"))
        for k in ("paid", "symbol"):
            if new.get(k) is None:
                merged[k] = prev.get(k)
    elif new.get("balance") is not None or new.get("paid") is not None:
        merged["pool_at"] = new["at"]
    else:
        merged["pool_at"] = prev.get("pool_at")
        for k in ("paid", "symbol"):
            if merged.get(k) is None:
                merged[k] = prev.get(k)
    if new.get("chain") is None and prev.get("chain") is not None:
        merged["chain"], merged["chain_tx"] = prev.get("chain"), prev.get("chain_tx")
        merged["chain_at"] = prev.get("chain_at", prev.get("at"))
    elif new.get("chain") is not None:
        merged["chain_at"] = new["at"]
    if new.get("eur") is None and new.get("usd") is None and prev.get("eur") is not None:
        for k in ("eur", "usd", "price_at"):
            merged[k] = prev.get(k)
    return merged


def _refresh(cfg, key, log):
    try:
        data = fetch(cfg)
    except Exception as ex:                        # fetch catches per source; this is the last guard
        data = {"at": time.time(), "errors": ["wallet.pool_failed"]}
        if log:
            log(f"wallet: {type(ex).__name__}: {ex}")
    with _LOCK:
        try:
            prev = _STATE["data"] if _STATE["key"] == key else None
            _STATE.update(at=time.time(), key=key, data=_merge(prev, data))
        finally:
            _STATE["busy"] = False                 # reset path: a failed merge must not leave "pending" forever


def status(cfg, log=None, now=None):
    """The cached status for /api/all. Starts a background refresh when the cache is older than CACHE_S or the
    config changed (other address/pool/coin). Never blocks. The address is not in the payload, only its mask."""
    cfg, errs = validate(cfg)
    if not cfg["enabled"]:
        return {"enabled": False}
    if errs:
        return {"enabled": True, "errors": errs}
    now = now or time.time()
    key = (cfg["address"], cfg["pool_api"], cfg["chain_api"], cfg["coingecko_id"])
    with _LOCK:
        stale = _STATE["key"] != key or now - _STATE["at"] > CACHE_S
        if stale and not _STATE["busy"]:
            _STATE["busy"] = True
            threading.Thread(target=_refresh, args=(cfg, key, log), daemon=True).start()
        data = dict(_STATE["data"]) if _STATE["key"] == key and _STATE["data"] else None
    out = {"enabled": True, "address_mask": mask(cfg["address"]), "pending": data is None}
    if data:
        out.update({k: data.get(k) for k in ("balance", "paid", "symbol", "eur", "usd", "price_at", "at",
                                              "pool_at", "chain", "chain_tx", "chain_at", "errors")})
        # total = coins in the wallet + coins the pool still owes. Only summed when the chain source is
        # configured and answered: a missing part must not make a smaller total look complete.
        parts = [data.get("balance"), data.get("chain")] if cfg["chain_api"] else [data.get("balance")]
        out["total"] = sum(parts) if all(v is not None for v in parts) else None
        out["chain_enabled"] = bool(cfg["chain_api"])
    return out
