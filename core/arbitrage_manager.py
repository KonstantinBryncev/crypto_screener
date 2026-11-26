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
        exchange_mapping = {
            "bybit": BybitExchange,
            "bingx": BingXExchange,
            "gate": GateExchange,
            "okx": OkxExchange,
        }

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
            if host_key not in self.hosts:
                continue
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
                else:
                    print(f"⚠️ [СЕТЬ] {exchange.upper():<7}: 0 пар прошло фильтр", flush=True)

            except Exception as ex_err:
                logger.error(f"🚨 [СЕТЬ] Ошибка парсинга тикеров {exchange.upper()}: {ex_err}")
                print(f"🚨 [СЕТЬ] {exchange.upper():<7}: ОШИБКА ({ex_err})", flush=True)

        if all_sets:
            all_discovered = set.union(*all_sets)
            valid_pairs = []
            self.symbols_volumes.clear()

            for pair in all_discovered:
                count = sum(1 for s in all_sets if pair in s)
                if count >= 2:
                    valid_pairs.append(pair)
                    vols = temp_volumes.get(pair, [self.min_volume_24h])
                    self.symbols_volumes[pair] = sum(vols) / len(vols)

            self.monitored_symbols = sorted(valid_pairs)
            print("-" * 65, flush=True)
            print(f"✅ [МЕНЕДЖЕР] К арбитражу готово {len(self.monitored_symbols)} общих пар (минимум на 2 биржах)!", flush=True)
            print("-" * 65 + "\n", flush=True)

    def _cleanup_cooldowns(self):
        """Удаляет устаревшие записи кулдауна, чтобы словарь не рос бесконечно."""
        now = time.time()
        ttl = self.signal_cooldown_seconds * 2
        stale = [k for k, ts in self.signal_cooldowns.items() if now - ts > ttl]
        for k in stale:
            del self.signal_cooldowns[k]

    async def start(self):
        print("\n" + "=" * 65, flush=True)
        print("🚀 СУПЕР-СКАНЕР ЗАПУЩЕН | АКТИВНЫЕ НАСТРОЙКИ:", flush=True)
        print("=" * 65, flush=True)
        print(f"   • Коридор чистого спреда : от {self.min_spread}% до {self.max_spread}%", flush=True)
        print(f"   • Рабочий объём ордера   : ${self.base_volume:,.2f} USDT", flush=True)
        print(f"   • Комиссия биржи (1 круг): {self.trade_fee}% (итого {self.trade_fee * 2:.2f}%)", flush=True)
        print(f"   • Мин. объём пары за 24ч : ${self.min_volume_24h:,.0f} USDT", flush=True)
        print(f"   • Глубина стакана (VWAP) : {self.orderbook_limit} уровней", flush=True)
        print(f"   • Батчинг и таймауты     : пачка {self.batch_size} | таймаут {self.batch_timeout}с | пауза {self.batch_delay}с", flush=True)
        print(f"   • Пауза полного цикла    : {self.scan_delay}с (мин. {self.min_cycle_sleep}с)", flush=True)
        print("=" * 65 + "\n", flush=True)

        await self.load_all_usdt_pairs()
        self._init_exchange_connectors()

        await asyncio.gather(*[ex.init_exchange() for ex in self.exchanges.values()])

        last_tunnel_refresh = time.time()

        while True:
            try:
                if time.time() - last_tunnel_refresh > self.tunnel_refresh_interval:
                    print("🔄 [МЕНЕДЖЕР] Плановое обновление Xray-туннеля...", flush=True)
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
                logger.error(f"🚨 [ЦИКЛ] Ошибка в главном цикле: {loop_err}")
                await asyncio.sleep(self.error_retry_delay)

    async def _scan_single_symbol(self, symbol: str):
        try:
            orderbooks = {}
            tasks = {
                exch_id: exch.fetch_order_book(symbol, limit=self.orderbook_limit)
                for exch_id, exch in self.exchanges.items()
            }
            results = await asyncio.gather(*tasks.values(), return_exceptions=True)

            for exch_id, ob in zip(tasks.keys(), results):
                if isinstance(ob, Exception):
                    continue
                if ob and ob.get("asks") and ob.get("bids"):
                    orderbooks[exch_id] = ob

            # Фильтр по отклонению от медианы (только если бирж >= 3)
            if len(orderbooks) >= 3:
                mid_prices = {}
                for ex_name, ob in orderbooks.items():
                    best_ask = float(ob["asks"][0][0])
                    best_bid = float(ob["bids"][0][0])
                    mid_prices[ex_name] = (best_ask + best_bid) / 2.0

                sorted_prices = sorted(mid_prices.values())
                median_price = sorted_prices[len(sorted_prices) // 2]

                filtered = {}
                for ex_name, ob in orderbooks.items():
                    dev = abs(mid_prices[ex_name] - median_price) / median_price * 100.0
                    if dev <= self.max_price_deviation_pct:
                        filtered[ex_name] = ob
                orderbooks = filtered

            if len(orderbooks) < 2:
                return

            exch_names = list(orderbooks.keys())
            pair_volume = self.symbols_volumes.get(symbol, 0.0)

            for i in range(len(exch_names)):
                for j in range(i + 1, len(exch_names)):
                    ex_a, ex_b = exch_names[i], exch_names[j]

                    res = await self.analyzer.calculate_spot_spread(
                        symbol=symbol,
                        exchange_a_name=ex_a,
                        orderbook_a=orderbooks[ex_a],
                        exchange_b_name=ex_b,
                        orderbook_b=orderbooks[ex_b],
                        volume_24h=pair_volume,
                        base_volume=self.base_volume,
                        min_spread_pct=self.min_spread,
                        max_spread_pct=self.max_spread,
                        trade_fee_pct=self.trade_fee,
                    )

                    if not res:
                        continue

                    pair_key = (res["symbol"], res["buy_exchange"], res["sell_exchange"])
                    now_ts = time.time()
                    if now_ts - self.signal_cooldowns.get(pair_key, 0.0) < self.signal_cooldown_seconds:
                        continue
                    self.signal_cooldowns[pair_key] = now_ts

                    self.db.save_possible_trade(
                        symbol=res["symbol"],
                        buy_ex=res["buy_exchange"],
                        sell_ex=res["sell_exchange"],
                        buy_p=res["buy_price"],
                        sell_p=res["sell_price"],
                        spread_pct=res["spread_pct"],
                        volume_24h=res["volume_24h"],
                    )

                    print("\n" + "🔥" * 20, flush=True)
                    print("🚨 [АРБИТРАЖНЫЙ СИГНАЛ] Найдена связка!", flush=True)
                    print(f"   -> Монета: {res['symbol']}", flush=True)
                    print(f"   -> Направление: [{res['buy_exchange']} -> {res['sell_exchange']}]", flush=True)
                    print(f"   -> Спред: {res['spread_pct']}%", flush=True)
                    print(f"   -> Купить по {res['buy_price']:.8g} | Продать по {res['sell_price']:.8g}", flush=True)
                    print(f"   -> Объём: ${pair_volume:.0f} | Сделка: ${self.base_volume}", flush=True)
                    print("=" * 40 + "\n", flush=True)

        except Exception as scan_err:
            logger.error(f"🚨 [СКАНЕР] Ошибка при сканировании {symbol}: {scan_err}")

    async def stop(self):
        print("\n🛑 [МЕНЕДЖЕР] Остановка сканера и закрытие туннеля...", flush=True)
        await self.network_client.close()