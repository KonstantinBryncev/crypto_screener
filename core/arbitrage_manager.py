# Файл: core/arbitrage_manager.py
import asyncio
import logging
import time

from exchanges.bybit import BybitExchange
from exchanges.bingx import BingXExchange
from exchanges.gate import GateExchange
from exchanges.okx import OkxExchange

from core.analyzer import ArbitrageAnalyzer
from database.db_manager import DatabaseManager
from network.client import AsyncHttpClient

logger = logging.getLogger("ArbitrageManager")

class ArbitrageManager:
    def __init__(self, config: dict):
        self.config = config
        arb = config.get("arbitrage", {})

        try:
            self.scan_delay = float(arb["scan_delay_seconds"])
            self.base_volume = float(arb["base_order_usdt"])
            self.min_spread = float(arb["min_spread_percent"])
            self.max_spread = float(arb["max_spread_percent"])
            self.trade_fee = float(arb["trade_fee_percent"])
            self.min_volume_24h = float(arb["min_volume_24h_usdt"])
            self.signal_cooldown_seconds = int(arb["signal_cooldown_seconds"])
            self.batch_size = int(arb["batch_size"])
            self.batch_timeout = float(arb["batch_timeout_seconds"])
            self.batch_delay = float(arb["batch_delay_seconds"])
            self.min_cycle_sleep = float(arb["min_cycle_sleep_seconds"])
            self.error_retry_delay = float(arb["error_retry_delay_seconds"])
            self.orderbook_limit = int(arb["orderbook_limit"])
            self.max_price_deviation_pct = float(arb["max_price_deviation_pct"])

            net = config["network"]
            self.tunnel_refresh_interval = float(net["tunnel_refresh_seconds"])
        except KeyError as e:
            raise ValueError(f"ОШИБКА В КОНФИГЕ: отсутствует обязательный ключ {e}")

        self.network_client = AsyncHttpClient(config)
        self.hosts = config.get("hosts", {})
        self.analyzer = ArbitrageAnalyzer(config)
        self.db = DatabaseManager(config)

        self.monitored_symbols = []
        self.symbols_volumes = {}
        self.exchanges = {}
        self.signal_cooldowns = {}

    def _init_exchange_connectors(self):
        exchange_mapping = {"bybit": BybitExchange, "bingx": BingXExchange, "gate": GateExchange, "okx": OkxExchange}
        self.exchanges.clear()
        for exch_id, exch_class in exchange_mapping.items():
            host_key = f"{exch_id}_base_url"
            if host_key in self.hosts:
                self.exchanges[exch_id] = exch_class(
                    network_client=self.network_client,
                    base_url=self.hosts[host_key],
                    monitored_symbols=self.monitored_symbols,
                )

    async def load_all_usdt_pairs(self):
        try:
            warmup_delay = float(self.config["network"]["tunnel_warmup_seconds"])
        except KeyError as e:
            raise ValueError(f"🚨 [КОНФИГ] Отсутствует ключ в секции 'network': {e}")

        tunnel_started = await self.network_client.init_tunnel()
        if tunnel_started:
            await asyncio.sleep(warmup_delay)

        print(f"🔄 [МЕНЕДЖЕР] Собираем пары к USDT с объёмом выше ${self.min_volume_24h:,}...", flush=True)

        exchanges_endpoints = {
            "bybit": "/v5/market/tickers?category=spot",
            "okx": "/api/v5/market/tickers?instType=SPOT",
            "bingx": f"/openApi/spot/v1/ticker/24hr?timestamp={int(time.time() * 1000)}",
            "gate": "/spot/tickers",
        }

        all_sets = []
        temp_volumes = {}

        for exchange, endpoint in exchanges_endpoints.items():
            host_key = f"{exchange}_base_url"
            if host_key not in self.hosts: continue
            try:
                base_url = self.hosts[host_key].rstrip("/")
                url = f"{base_url}{endpoint}"
                data = await self.network_client.fetch_json(url, method="GET")
                if not data:
                    print(f"⚠️ [СЕТЬ] {exchange.upper():<7}: пустой ответ", flush=True)
                    continue

                ex_pairs = set()
                if exchange == "bybit":
                    for item in data.get("result", {}).get("list", []):
                        symbol = item.get("symbol", "")
                        if symbol.endswith("USDT"):
                            vol = float(item.get("volume24h", 0)) * float(item.get("lastPrice", 0))
                            if vol >= self.min_volume_24h:
                                pair_name = f"{symbol.replace('USDT', '')}/USDT"
                                ex_pairs.add(pair_name)
                                temp_volumes.setdefault(pair_name, []).append(vol)
                elif exchange == "okx":
                    for item in data.get("data", []):
                        inst_id = item.get("instId", "")
                        if inst_id.endswith("-USDT"):
                            vol = float(item.get("volCcy24h", 0))
                            if vol >= self.min_volume_24h:
                                pair_name = f"{inst_id.split('-')[0]}/USDT"
                                ex_pairs.add(pair_name)
                                temp_volumes.setdefault(pair_name, []).append(vol)
                elif exchange == "bingx":
                    tickers_list = data.get("data", [])
                    if isinstance(tickers_list, list):
                        for item in tickers_list:
                            symbol = item.get("symbol", "")
                            if symbol.endswith("-USDT"):
                                vol = float(item.get("quoteVolume", 0) or 0)
                                if vol == 0:
                                    vol = float(item.get("volume", 0) or 0) * float(item.get("lastPrice", 0) or 0)
                                if vol >= self.min_volume_24h:
                                    pair_name = f"{symbol.split('-')[0]}/USDT"
                                    ex_pairs.add(pair_name)
                                    temp_volumes.setdefault(pair_name, []).append(vol)
                elif exchange == "gate":
                    if isinstance(data, list):
                        for item in data:
                            cp = item.get("currency_pair", "")
                            if cp.endswith("_USDT"):
                                vol = float(item.get("quote_volume", 0) or 0)
                                if vol >= self.min_volume_24h:
                                    pair_name = f"{cp.split('_')[0].upper()}/USDT"
                                    ex_pairs.add(pair_name)
                                    temp_volumes.setdefault(pair_name, []).append(vol)

                if ex_pairs:
                    all_sets.append(ex_pairs)
                    print(f"🔹 [СЕТЬ] {exchange.upper():<7}: загружено {len(ex_pairs)} пар", flush=True)
            except Exception as ex_err:
                logger.error(f"🚨 [СЕТЬ] Ошибка парсинга тикеров {exchange.upper()}: {ex_err}")

        if all_sets:
            all_discovered = set.union(*all_sets)
            self.symbols_volumes.clear()
            for pair in all_discovered:
                vols = temp_volumes.get(pair, [self.min_volume_24h])
                self.symbols_volumes[pair] = sum(vols) / len(vols)

            self.monitored_symbols = sorted(list(all_discovered))
            print("-" * 65, flush=True)
            print(f"✅ [МЕНЕДЖЕР] В базу пойдут все {len(self.monitored_symbols)} пар (без фильтра пересечения)!", flush=True)
            print("-" * 65 + "\n", flush=True)

    def _cleanup_cooldowns(self):
        now = time.time()
        ttl = self.signal_cooldown_seconds * 2
        stale = [k for k, ts in self.signal_cooldowns.items() if now - ts > ttl]
        for k in stale: del self.signal_cooldowns[k]

    async def start(self):
        await self.load_all_usdt_pairs()
        self._init_exchange_connectors()
        await asyncio.gather(*[ex.init_exchange() for ex in self.exchanges.values()])

        last_tunnel_refresh = time.time()
        while True:
            try:
                if time.time() - last_tunnel_refresh > self.tunnel_refresh_interval:
                    await self.network_client.init_tunnel()
                    last_tunnel_refresh = time.time()

                t_start = time.time()
                for i in range(0, len(self.monitored_symbols), self.batch_size):
                    batch = self.monitored_symbols[i:i + self.batch_size]
                    tasks = [self._scan_single_symbol(symbol) for symbol in batch]
                    try:
                        await asyncio.wait_for(asyncio.gather(*tasks), timeout=self.batch_timeout)
                    except asyncio.TimeoutError:
                        pass
                    await asyncio.sleep(self.batch_delay)

                self._cleanup_cooldowns()
                elapsed = time.time() - t_start
                await asyncio.sleep(max(self.min_cycle_sleep, self.scan_delay - elapsed))
            except Exception as loop_err:
                await asyncio.sleep(self.error_retry_delay)

    async def _scan_single_symbol(self, symbol: str):
        try:
            orderbooks = {}
            tasks = {exch_id: exch.fetch_order_book(symbol, limit=self.orderbook_limit) for exch_id, exch in self.exchanges.items()}
            results = await asyncio.gather(*tasks.values(), return_exceptions=True)

            for exch_id, ob in zip(tasks.keys(), results):
                if isinstance(ob, Exception): continue
                if ob and ob.get("asks") and ob.get("bids"): orderbooks[exch_id] = ob

            if len(orderbooks) >= 3:
                mid_prices = {}
                for ex_name, ob in orderbooks.items():
                    mid_prices[ex_name] = (float(ob["asks"][0][0]) + float(ob["bids"][0][0])) / 2.0
                sorted_prices = sorted(mid_prices.values())
                median_price = sorted_prices[len(sorted_prices) // 2]
                filtered = {}
                for ex_name, ob in orderbooks.items():
                    dev = abs(mid_prices[ex_name] - median_price) / median_price * 100.0
                    if dev <= self.max_price_deviation_pct: filtered[ex_name] = ob
                orderbooks = filtered

            if len(orderbooks) < 2: return

            exch_names = list(orderbooks.keys())
            pair_volume = self.symbols_volumes.get(symbol, 0.0)

            for i in range(len(exch_names)):
                for j in range(i + 1, len(exch_names)):
                    ex_a, ex_b = exch_names[i], exch_names[j]
                    res = await self.analyzer.calculate_spot_spread(
                        symbol=symbol, exchange_a_name=ex_a, orderbook_a=orderbooks[ex_a],
                        exchange_b_name=ex_b, orderbook_b=orderbooks[ex_b], volume_24h=pair_volume,
                        base_volume=self.base_volume, min_spread_pct=self.min_spread,
                        max_spread_pct=self.max_spread, trade_fee_pct=self.trade_fee,
                    )
                    if not res: continue

                    pair_key = (res["symbol"], res["buy_exchange"], res["sell_exchange"])
                    now_ts = time.time()
                    if now_ts - self.signal_cooldowns.get(pair_key, 0.0) < self.signal_cooldown_seconds: continue
                    self.signal_cooldowns[pair_key] = now_ts

                    self.db.save_possible_trade(
                        symbol=res["symbol"], buy_ex=res["buy_exchange"], sell_ex=res["sell_exchange"],
                        buy_p=res["buy_price"], sell_p=res["sell_price"], spread_pct=res["spread_pct"], volume_24h=res["volume_24h"],
                    )
                    print(f"🔥 Сигнал: {res['symbol']} | {res['buy_exchange']}->{res['sell_exchange']} | Спред: {res['spread_pct']}%", flush=True)
        except Exception as e:
            pass

    async def stop(self):
        await self.network_client.close()