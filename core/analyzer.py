# Файл: core/analyzer.py
import logging

logger = logging.getLogger("ArbitrageAnalyzer")


class ArbitrageAnalyzer:
    """
    Математическое ядро межбиржевого арбитража.
    Считает средневзвешенную цену по глубине стаканов (VWAP),
    вычитает двойную комиссию и возвращает валидную связку.
    НЕ работает с БД — это задача ArbitrageManager.
    """

    def __init__(self, config: dict):
        if not config:
            raise ValueError("🚨 [ANALYZER] Передан пустой словарь конфигурации!")

        try:
            arb = config["arbitrage"]
            self.min_spread_pct = float(arb["min_spread_percent"])
            self.max_spread_pct = float(arb["max_spread_percent"])
            self.trade_fee_pct = float(arb["trade_fee_percent"])
            self.base_order_usdt = float(arb["base_order_usdt"])
        except KeyError as e:
            raise ValueError(f"🚨 [КОНФИГ] В секции 'arbitrage' отсутствует обязательный ключ: {e}")

    def _calc_real_direction(self, buy_asks: list, sell_bids: list, target_usdt: float, fee_pct: float):
        """
        Симулирует покупку на target_usdt по asks и продажу по bids.
        Возвращает (avg_buy, avg_sell, net_spread_pct) или (0, 0, -999) при нехватке ликвидности.
        """
        remaining_usdt = target_usdt
        total_coins = 0.0

        # 1. Идём вглубь стакана asks на бирже покупки
        for level in buy_asks:
            if not isinstance(level, (list, tuple)) or len(level) < 2:
                continue
            price, amount = float(level[0]), float(level[1])
            if price <= 0 or amount <= 0:
                continue

            level_usdt = price * amount
            if level_usdt >= remaining_usdt:
                total_coins += remaining_usdt / price
                remaining_usdt = 0.0
                break
            total_coins += amount
            remaining_usdt -= level_usdt

        if remaining_usdt > 0.01 or total_coins <= 0:
            return 0.0, 0.0, -999.0

        avg_buy = target_usdt / total_coins

        # 2. Идём вглубь bids на бирже продажи
        remaining_coins = total_coins
        total_usdt = 0.0
        for level in sell_bids:
            if not isinstance(level, (list, tuple)) or len(level) < 2:
                continue
            price, amount = float(level[0]), float(level[1])
            if price <= 0 or amount <= 0:
                continue

            if amount >= remaining_coins:
                total_usdt += remaining_coins * price
                remaining_coins = 0.0
                break
            total_usdt += amount * price
            remaining_coins -= amount

        if remaining_coins > 1e-8 or total_usdt <= 0:
            return 0.0, 0.0, -999.0

        avg_sell = total_usdt / total_coins
        raw_spread = ((avg_sell - avg_buy) / avg_buy) * 100.0
        net_spread = raw_spread - (fee_pct * 2.0)

        return avg_buy, avg_sell, net_spread

    async def calculate_spot_spread(self, symbol: str, **kwargs) -> dict:
        """
        Считает VWAP-спред в обоих направлениях, выбирает лучшее
        и возвращает dict, если оно попало в коридор [min; max].
        """
        try:
            ex_a = kwargs.get("exchange_a_name")
            ex_b = kwargs.get("exchange_b_name")
            ob_a = kwargs.get("orderbook_a")
            ob_b = kwargs.get("orderbook_b")
            vol_24h = float(kwargs.get("volume_24h", 0.0))

            min_thr = float(kwargs.get("min_spread_pct", self.min_spread_pct))
            max_thr = float(kwargs.get("max_spread_pct", self.max_spread_pct))
            fee = float(kwargs.get("trade_fee_pct", self.trade_fee_pct))
            order_usdt = float(kwargs.get("base_volume", self.base_order_usdt))

            if not ob_a or not ob_b or not ex_a or not ex_b or order_usdt <= 0:
                return {}

            asks_a, bids_a = ob_a.get("asks", []), ob_a.get("bids", [])
            asks_b, bids_b = ob_b.get("asks", []), ob_b.get("bids", [])
            if not asks_a or not bids_a or not asks_b or not bids_b:
                return {}

            buy_p1, sell_p1, net1 = self._calc_real_direction(asks_a, bids_b, order_usdt, fee)
            buy_p2, sell_p2, net2 = self._calc_real_direction(asks_b, bids_a, order_usdt, fee)

            if net1 >= net2:
                if min_thr <= net1 <= max_thr:
                    return {
                        "symbol": symbol.upper(),
                        "buy_exchange": str(ex_a).upper(),
                        "sell_exchange": str(ex_b).upper(),
                        "buy_price": round(buy_p1, 8),
                        "sell_price": round(sell_p1, 8),
                        "spread_pct": round(net1, 3),
                        "volume_24h": vol_24h,
                    }
            else:
                if min_thr <= net2 <= max_thr:
                    return {
                        "symbol": symbol.upper(),
                        "buy_exchange": str(ex_b).upper(),
                        "sell_exchange": str(ex_a).upper(),
                        "buy_price": round(buy_p2, 8),
                        "sell_price": round(sell_p2, 8),
                        "spread_pct": round(net2, 3),
                        "volume_24h": vol_24h,
                    }

        except Exception as e:
            logger.error(f"🚨 [ANALYZER] Ошибка расчёта {symbol}: {e}")
            print(f"🚨 [ANALYZER]: Ошибка расчёта {symbol}: {e}", flush=True)

        return {}