#!/usr/bin/env python3
"""Загрузка данных для проекта «Хеджирование IL в Uniswap V3».

Запуск (из папки mathematical-finance/project):
    python3 code/fetch_data.py

Только стандартная библиотека + системный curl (без проблем с SSL-сертификатами Python на macOS).
Все файлы пишутся в data/raw/. Каждый источник грузится независимо: если один упал,
остальные всё равно скачаются, итог печатается в конце и в data/raw/fetch_log.txt.

Источники (все публичные, без ключей):
  1. Binance spot ETHUSDT, 1h свечи            -> eth_spot_1h.csv
  2. Binance USDT-M perp ETHUSDT, 1h свечи     -> eth_perp_1h.csv
  3. Binance funding ETHUSDT (8h)              -> funding_binance.csv
  4. Hyperliquid funding ETH (1h)              -> funding_hyperliquid.csv
  5. Deribit DVOL ETH (индекс подраз. вол.), 1h -> dvol_eth_1h.csv
  6. Deribit: текущий срез опционов ETH        -> deribit_options_snapshot.csv
  7. DefiLlama: TVL и доходность комиссий пулов Uniswap V3 WETH/USDC 0.05% и 0.3% (дневные)
                                               -> pool_fees_005.csv, pool_fees_030.csv
  8. (необязательно) The Graph: почасовые данные пулов с ликвидностью.
     Нужен бесплатный ключ: export THEGRAPH_API_KEY=...  -> pool_hour_005.csv, pool_hour_030.csv
"""
import csv
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone

START = "2024-01-01"
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "..", "data", "raw")
os.makedirs(OUT, exist_ok=True)

LOG = []


def log(msg):
    print(msg, flush=True)
    LOG.append(msg)


def ms(date_str):
    return int(datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)


def now_ms():
    return int(time.time() * 1000)


def iso(t_ms):
    return datetime.fromtimestamp(t_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def http(url, payload=None, retries=4):
    cmd = ["curl", "-sS", "--fail-with-body", "-m", "60", "-H", "Accept: application/json"]
    if payload is not None:
        cmd += ["-H", "Content-Type: application/json", "-X", "POST", "--data", json.dumps(payload)]
    cmd.append(url)
    last = ""
    for k in range(retries):
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode == 0:
            return json.loads(r.stdout)
        last = (r.stderr or "") + (r.stdout or "")[:300]
        time.sleep(2 * (k + 1))
    raise RuntimeError(f"{url}: {last.strip()[:400]}")


def write_csv(name, header, rows):
    path = os.path.join(OUT, name)
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    return path


def klines(base, symbol, name):
    start, end = ms(START), now_ms()
    rows, t = {}, start
    while t < end:
        url = f"{base}?symbol={symbol}&interval=1h&startTime={t}&limit=1000"
        data = http(url)
        if not data:
            break
        for k in data:
            rows[k[0]] = [k[0], k[1], k[2], k[3], k[4], k[5], k[7]]
        t = data[-1][0] + 3600_000
        time.sleep(0.15)
    out = [rows[k] for k in sorted(rows)]
    write_csv(name, ["open_time_ms", "open", "high", "low", "close", "volume_base", "volume_quote"], out)
    log(f"  {name}: {len(out)} строк, {iso(out[0][0])} … {iso(out[-1][0])}")


def binance_spot():
    for base in ("https://api.binance.com/api/v3/klines", "https://data-api.binance.vision/api/v3/klines"):
        try:
            return klines(base, "ETHUSDT", "eth_spot_1h.csv")
        except Exception as e:  # noqa: BLE001
            log(f"  {base} не ответил ({e}); пробую зеркало")
    raise RuntimeError("Binance spot недоступен")


def binance_perp():
    klines("https://fapi.binance.com/fapi/v1/klines", "ETHUSDT", "eth_perp_1h.csv")


def binance_funding():
    start, end = ms(START), now_ms()
    rows, t = {}, start
    while t < end:
        data = http(f"https://fapi.binance.com/fapi/v1/fundingRate?symbol=ETHUSDT&startTime={t}&limit=1000")
        if not data:
            break
        for d in data:
            rows[d["fundingTime"]] = [d["fundingTime"], d["fundingRate"], d.get("markPrice", "")]
        t = data[-1]["fundingTime"] + 1
        if len(data) < 1000:
            break
        time.sleep(0.2)
    out = [rows[k] for k in sorted(rows)]
    write_csv("funding_binance.csv", ["time_ms", "funding_rate", "mark_price"], out)
    log(f"  funding_binance.csv: {len(out)} строк, {iso(out[0][0])} … {iso(out[-1][0])}")


def hyperliquid_funding():
    start, end = ms(START), now_ms()
    rows, t = {}, start
    while t < end:
        data = http("https://api.hyperliquid.xyz/info", {"type": "fundingHistory", "coin": "ETH", "startTime": t})
        if not data:
            break
        for d in data:
            rows[d["time"]] = [d["time"], d["fundingRate"], d.get("premium", "")]
        nt = data[-1]["time"] + 1
        if nt <= t:
            break
        t = nt
        time.sleep(0.3)
    out = [rows[k] for k in sorted(rows)]
    write_csv("funding_hyperliquid.csv", ["time_ms", "funding_rate", "premium"], out)
    log(f"  funding_hyperliquid.csv: {len(out)} строк, {iso(out[0][0])} … {iso(out[-1][0])}")


def deribit_dvol():
    start, end = ms(START), now_ms()
    rows = {}
    for _ in range(500):
        url = ("https://www.deribit.com/api/v2/public/get_volatility_index_data"
               f"?currency=ETH&start_timestamp={start}&end_timestamp={end}&resolution=3600")
        res = http(url)["result"]
        for d in res.get("data", []):
            rows[d[0]] = d[:5]
        cont = res.get("continuation")
        if not cont or cont <= start or not res.get("data"):
            break
        end = cont
        time.sleep(0.2)
    out = [rows[k] for k in sorted(rows)]
    write_csv("dvol_eth_1h.csv", ["time_ms", "open", "high", "low", "close"], out)
    log(f"  dvol_eth_1h.csv: {len(out)} строк, {iso(out[0][0])} … {iso(out[-1][0])}")


def deribit_snapshot():
    res = http("https://www.deribit.com/api/v2/public/get_book_summary_by_currency?currency=ETH&kind=option")["result"]
    keys = ["instrument_name", "underlying_price", "mark_price", "bid_price", "ask_price", "mark_iv",
            "open_interest", "volume", "creation_timestamp"]
    write_csv("deribit_options_snapshot.csv", keys, [[d.get(k, "") for k in keys] for d in res])
    log(f"  deribit_options_snapshot.csv: {len(res)} опционов")


def defillama_pools():
    pools = http("https://yields.llama.fi/pools")["data"]
    cand = [p for p in pools if p.get("project") == "uniswap-v3" and p.get("chain") == "Ethereum"
            and set(str(p.get("symbol", "")).upper().split("-")) == {"USDC", "WETH"}]
    write_csv("defillama_candidates.csv", ["pool", "symbol", "poolMeta", "tvlUsd", "apyBase"],
              [[p["pool"], p["symbol"], p.get("poolMeta"), p.get("tvlUsd"), p.get("apyBase")] for p in cand])
    for tag, meta in (("005", "0.05"), ("030", "0.3")):
        sel = [p for p in cand if str(p.get("poolMeta") or "").startswith(meta)]
        if not sel:
            log(f"  DefiLlama: пул {meta}% не найден, см. defillama_candidates.csv")
            continue
        p = max(sel, key=lambda q: q.get("tvlUsd") or 0)
        data = http(f"https://yields.llama.fi/chart/{p['pool']}")["data"]
        rows = [[d["timestamp"][:10], d.get("tvlUsd"), d.get("apyBase"), d.get("apy")] for d in data
                if d["timestamp"][:10] >= START]
        write_csv(f"pool_fees_{tag}.csv", ["date", "tvl_usd", "apy_base_pct", "apy_pct"], rows)
        log(f"  pool_fees_{tag}.csv: {len(rows)} дней ({p['symbol']} {p.get('poolMeta')}, id {p['pool']})")


POOLS = {"005": "0x88e6a0c2ddd26feeb64f039a2c41296fcb3f5640", "030": "0x8ad599c3a0ff1de082011efddc58f1908eb6e6d8"}
SUBGRAPH = "5zvR82QoaXYFyDEKLZ9t6v9adgnptxYpKpSbxtgVENFV"  # Uniswap V3, Ethereum mainnet


def thegraph_pools():
    key = os.environ.get("THEGRAPH_API_KEY")
    if not key:
        log("  пропущено: нет THEGRAPH_API_KEY (необязательный источник)")
        return
    url = f"https://gateway.thegraph.com/api/{key}/subgraphs/id/{SUBGRAPH}"
    fields = ["periodStartUnix", "liquidity", "sqrtPrice", "tick", "token0Price", "token1Price",
              "volumeUSD", "feesUSD", "tvlUSD", "close"]
    for tag, addr in POOLS.items():
        t, rows = ms(START) // 1000 - 1, []
        while True:
            q = ("{ poolHourDatas(first: 1000, orderBy: periodStartUnix, orderDirection: asc, "
                 f'where: {{pool: "{addr}", periodStartUnix_gt: {t}}}) {{ {" ".join(fields)} }} }}')
            data = http(url, {"query": q})
            if "errors" in data:
                raise RuntimeError(str(data["errors"])[:300])
            batch = data["data"]["poolHourDatas"]
            if not batch:
                break
            rows += [[d[k] for k in fields] for d in batch]
            t = int(batch[-1]["periodStartUnix"])
            time.sleep(0.2)
        write_csv(f"pool_hour_{tag}.csv", fields, rows)
        log(f"  pool_hour_{tag}.csv: {len(rows)} часов")


def main():
    log(f"Загрузка данных с {START}, папка {os.path.abspath(OUT)}")
    ok, bad = [], []
    for name, fn in [("Binance spot", binance_spot), ("Binance perp", binance_perp),
                     ("Binance funding", binance_funding), ("Hyperliquid funding", hyperliquid_funding),
                     ("Deribit DVOL", deribit_dvol), ("Deribit опционы (срез)", deribit_snapshot),
                     ("DefiLlama пулы", defillama_pools), ("The Graph пулы", thegraph_pools)]:
        log(f"{name}…")
        try:
            fn()
            ok.append(name)
        except Exception as e:  # noqa: BLE001
            log(f"  ОШИБКА: {e}")
            bad.append(name)
    log("")
    log(f"Готово: {', '.join(ok) or '-'}")
    if bad:
        log(f"Не скачалось: {', '.join(bad)}")
    with open(os.path.join(OUT, "fetch_log.txt"), "w") as f:
        f.write("\n".join(LOG) + "\n")


if __name__ == "__main__":
    sys.exit(main())
