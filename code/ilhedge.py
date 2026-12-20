"""Ядро модели: позиция Uniswap V3, греки, LVR, статическая репликация Карра--Мадана,
цены опционов (Блэк, r = 0) и правила дельта-хеджа.

Обозначения как в отчёте: P -- цена ETH в USDC, [pa, pb] -- диапазон позиции, L -- ликвидность.
Время -- в годах.
"""
import numpy as np
from scipy.stats import norm

YEAR_H = 365 * 24  # часов в году


class V3Position:
    """Позиция с ликвидностью L на диапазоне [pa, pb]. pa=0, pb=inf -- позиция V2."""

    def __init__(self, L, pa, pb):
        self.L, self.pa, self.pb = float(L), float(pa), float(pb)
        self.spa = np.sqrt(self.pa)
        self.ispb = 0.0 if np.isinf(self.pb) else 1.0 / np.sqrt(self.pb)

    @classmethod
    def from_capital(cls, capital, P0, pa, pb):
        unit = cls(1.0, pa, pb)
        return cls(capital / unit.value(P0), pa, pb)

    def _sp(self, P):
        return np.sqrt(np.clip(P, self.pa, self.pb))

    def x(self, P):  # ETH в позиции = дельта
        return self.L * (1.0 / self._sp(P) - self.ispb)

    def y(self, P):  # USDC в позиции
        return self.L * (self._sp(P) - self.spa)

    def value(self, P):
        return self.x(P) * P + self.y(P)

    delta = x

    def in_range(self, P):
        return (P > self.pa) & (P < self.pb)

    def gamma(self, P):
        return np.where(self.in_range(P), -self.L / (2.0 * np.power(P, 1.5)), 0.0)

    def lvr_rate(self, P, sigma):
        """Мгновенный LVR в USDC/год: sigma^2 P^2 |V''| / 2 = sigma^2 L sqrt(P) / 4 в диапазоне."""
        return np.where(self.in_range(P), sigma ** 2 * self.L * np.sqrt(P) / 4.0, 0.0)

    def il_vs_hodl(self, P, P0):
        """g(P) = V_HODL(P) - V(P) >= 0, где HODL -- держать x(P0), y(P0)."""
        return self.value(P0) + self.x(P0) * (P - P0) - self.value(P)


# ---------- Блэк (r = 0, форвард = спот) ----------

def black(F, K, T, vol, call):
    F, K = np.asarray(F, float), np.asarray(K, float)
    sd = vol * np.sqrt(T)
    d1 = (np.log(F / K) + 0.5 * sd * sd) / sd
    d2 = d1 - sd
    if call:
        return F * norm.cdf(d1) - K * norm.cdf(d2)
    return K * norm.cdf(-d2) - F * norm.cdf(-d1)


def implied_vol(price, F, K, T, call, lo=1e-3, hi=5.0):
    """Подразумеваемая волатильность бисекцией (векторизовано)."""
    price, F, K, T = (np.asarray(a, float) for a in (price, F, K, T))
    a, b = np.full(price.shape, lo), np.full(price.shape, hi)
    for _ in range(80):
        m = 0.5 * (a + b)
        hi_side = black(F, K, T, m, call) > price
        b = np.where(hi_side, m, b)
        a = np.where(hi_side, a, m)
    return 0.5 * (a + b)


# ---------- Статическая репликация (Карр--Мадан) ----------

def carr_madan_strip(pos, P0, n_side=6):
    """Дискретная полоса опционов, реплицирующая g(P) = V_HODL - V на узлах.

    Узлы: n_side+1 страйков на [pa, P0] и на [P0, pb] (геометрическая сетка).
    Возвращает (puts, calls): списки (K, вес в ETH). Кусочно-линейная интерполяция
    выпуклой g на узлах реплицируется точно; вне [pa, pb] g линейна, поэтому
    ошибка есть только внутри ячеек сетки.
    """
    left = np.geomspace(pos.pa, P0, n_side + 1)
    right = np.geomspace(P0, pos.pb, n_side + 1)
    knots = np.concatenate([left, right[1:]])
    g = pos.il_vs_hodl(knots, P0)
    slopes = np.diff(g) / np.diff(knots)  # наклоны интерполянта на ячейках
    i0 = n_side  # индекс P0 в knots
    puts, calls = [], []
    # путы: при движении от P0 влево наклон по модулю растёт
    s_prev = 0.0
    for i in range(i0, 0, -1):
        s = -slopes[i - 1]  # наклон слева от knots[i], взятый со знаком "вниз"
        puts.append((knots[i], s - s_prev))
        s_prev = s
    # ниже pa g линейна с наклоном -(x(pa)-x(P0)); последний вес -- в узле pa
    s_out = pos.x(pos.pa) - pos.x(P0)
    puts.append((knots[0], s_out - s_prev))
    s_prev = 0.0
    for i in range(i0, len(knots) - 1):
        s = slopes[i]
        calls.append((knots[i], s - s_prev))
        s_prev = s
    s_out = pos.x(P0) - pos.x(pos.pb)
    calls.append((knots[-1], s_out - s_prev))
    puts = [(K, w) for K, w in puts if abs(w) > 1e-12]
    calls = [(K, w) for K, w in calls if abs(w) > 1e-12]
    return puts, calls


def strip_payoff(puts, calls, P):
    P = np.asarray(P, float)
    out = np.zeros_like(P)
    for K, w in puts:
        out += w * np.maximum(K - P, 0.0)
    for K, w in calls:
        out += w * np.maximum(P - K, 0.0)
    return out


def strip_price(puts, calls, F, T, vol):
    """Цена полосы по Блэку; vol -- число или функция vol(K)."""
    v = (lambda K: vol) if np.isscalar(vol) else vol
    return (sum(w * black(F, K, T, v(K), call=False) for K, w in puts)
            + sum(w * black(F, K, T, v(K), call=True) for K, w in calls))


# ---------- Правила хеджа ----------

def ww_halfwidth(pos, P, k, gamma_risk):
    """Полуширина полосы Уолли--Уилмотта: (3 k P Gamma^2 / (2 gamma))^{1/3}, в ETH."""
    G = pos.gamma(P)
    return np.cbrt(1.5 * k * P * G * G / gamma_risk)


def leland_number(k, sigma, dt):
    """Le = 2k sqrt(2/pi) / (sigma sqrt(dt)), k -- издержки в одну сторону."""
    return 2.0 * k * np.sqrt(2.0 / np.pi) / (sigma * np.sqrt(dt))
