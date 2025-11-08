import requests
import pandas as pd
import numpy as np
import time
from datetime import datetime, timedelta
import pytz
import warnings
import threading
from flask import Flask, jsonify, request
from flask_cors import CORS

warnings.filterwarnings('ignore')


# =====================================
#          ENHANCED UPSTOX BOT
# =====================================

class EnhancedUpstoxAutoTrader:
    def __init__(self, api_key, api_secret, access_token, initial_cash=100000):
        self.api_key = api_key
        self.api_secret = api_secret
        self.access_token = access_token
        self.base_url = "https://api.upstox.com/v2"

        # Portfolio
        self.initial_capital = initial_cash
        self.cash = initial_cash
        self.portfolio = {}
        self.positions = {}
        self.trade_history = []

        # Cache
        self.price_cache = {}

        # Risk parameters
        self.max_position_size = 0.30
        self.min_capital = 10000
        self.max_risk_per_trade = 0.03
        self.max_positions = 8

        # ATR SL/TP
        self.atr_period = 10
        self.stop_loss_atr_multiplier = 1.0
        self.take_profit_atr_multiplier = 1.8
        self.min_risk_reward_ratio = 1.0  # Reduced from 1.2

        # Momentum and Volume - UPDATED FOR MORE SENSITIVITY
        self.momentum_period = 3  # Reduced from 5
        self.volume_sma_period = 15
        self.support_resistance_period = 30
        self.min_volume_spike = 1.1  # Reduced from 1.3
        self.scan_interval = 15

        # Market timing
        self.market_start_time = "09:15"
        self.market_end_time = "15:25"

        # Automation
        self.is_auto_trading = False
        self.auto_trade_thread = None
        self.recent_exits = {}
        self.exit_cooldown_minutes = 10

        self.stocks = {
            'NEWGEN': 'NSE_EQ|INE619B01017',
            'ICICIGI': 'NSE_EQ|INE765G01017',
            'TATACOMM': 'NSE_EQ|INE151A01013',
            'HDFCLIFE': 'NSE_EQ|INE795G01014',
            'MARUTI': 'NSE_EQ|INE585B01010',
            'IDEA': 'NSE_EQ|INE669E01016',
            'MCX': 'NSE_EQ|INE745G01035',
            'LGEINDIA': 'NSE_EQ|INE198A01012',
            'ANANTRAJ': 'NSE_EQ|INE242C01024'
        }

    def get_headers(self):
        return {'Authorization': f'Bearer {self.access_token}', 'Accept': 'application/json'}

    def test_connection(self):
        try:
            url = f"{self.base_url}/user/profile"
            res = requests.get(url, headers=self.get_headers(), timeout=10)
            if res.status_code == 200:
                data = res.json()
                return data.get('status') == 'success'
            return False
        except:
            return False

    def is_market_open(self):
        ist = pytz.timezone('Asia/Kolkata')
        now = datetime.now(ist)
        if now.weekday() >= 5:
            return False
        return self.market_start_time <= now.strftime("%H:%M") <= self.market_end_time

    def get_live_price(self, symbol):
        if not self.is_market_open():
            return self.price_cache.get(symbol)
        try:
            url = f"{self.base_url}/market-quote/ltp"
            params = {'instrument_key': self.stocks.get(symbol)}
            res = requests.get(url, headers=self.get_headers(), params=params, timeout=10)
            if res.status_code == 200:
                data = res.json()
                if 'data' in data:
                    key = list(data['data'].keys())[0]
                    quote = data['data'][key]
                    ltp = quote.get('last_price', 0)
                    info = {
                        'symbol': symbol,
                        'ltp': float(ltp),
                        'volume': quote.get('volume', 0),
                        'high': quote.get('ohlc', {}).get('high', ltp),
                        'low': quote.get('ohlc', {}).get('low', ltp),
                        'open': quote.get('ohlc', {}).get('open', ltp),
                        'timestamp': datetime.now()
                    }
                    self.price_cache[symbol] = info
                    return info
            return self.price_cache.get(symbol)
        except:
            return self.price_cache.get(symbol)

    def get_historical_data(self, symbol, days=5):
        try:
            instrument_key = self.stocks.get(symbol)
            to_date = datetime.now()
            from_date = to_date - timedelta(days=days)
            url = f"{self.base_url}/historical-candle/{instrument_key}/1minute/{to_date.strftime('%Y-%m-%d')}/{from_date.strftime('%Y-%m-%d')}"
            res = requests.get(url, headers=self.get_headers(), timeout=10)
            if res.status_code == 200:
                data = res.json()
                if data.get('status') == 'success':
                    candles = data['data']['candles']
                    df = pd.DataFrame(candles, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume', 'oi'])
                    df['timestamp'] = pd.to_datetime(df['timestamp'])
                    return df.sort_values('timestamp').dropna()
        except:
            pass
        return None

    def calculate_atr(self, df, period=10):
        df['prev_close'] = df['close'].shift(1)
        df['tr'] = df[['high', 'low', 'prev_close']].apply(
            lambda x: max(x[0] - x[1], abs(x[0] - x[2]), abs(x[1] - x[2])), axis=1)
        return df['tr'].rolling(window=period).mean().iloc[-1]

    def calculate_momentum_indicators(self, df):
        mom = ((df['close'].iloc[-1] - df['close'].iloc[-self.momentum_period]) / df['close'].iloc[-self.momentum_period]) * 100
        df['sma5'] = df['close'].rolling(5).mean()
        df['sma20'] = df['close'].rolling(20).mean()
        signal = 'BULLISH' if df['sma5'].iloc[-1] > df['sma20'].iloc[-1] else 'BEARISH'
        return {'momentum': mom, 'sma_signal': signal}

    def calculate_volume_analysis(self, df):
        df['avg_vol'] = df['volume'].rolling(15).mean()
        ratio = df['volume'].iloc[-1] / df['avg_vol'].iloc[-1]
        return {'volume_ratio': ratio, 'is_spike': ratio > self.min_volume_spike}

    def calculate_stop_loss_take_profit(self, price, atr, side):
        if side == 'BUY':
            sl = price - self.stop_loss_atr_multiplier * atr
            tp = price + self.take_profit_atr_multiplier * atr
        else:
            sl = price + self.stop_loss_atr_multiplier * atr
            tp = price - self.take_profit_atr_multiplier * atr
        return round(sl, 2), round(tp, 2)

    def generate_trading_signal(self, symbol, live, hist):
        """
        Enhanced signal generation with more sensitive scoring
        """
        if not live or hist is None:
            return 'HOLD', {}
        
        atr = self.calculate_atr(hist)
        mom = self.calculate_momentum_indicators(hist)
        vol = self.calculate_volume_analysis(hist)
        
        score = 0
        reasons = []
        
        # 1. MOMENTUM SCORING (0-40 points) - More granular
        momentum = mom['momentum']
        if momentum > 0.5:
            score += 40
            reasons.append("Strong positive momentum")
        elif momentum > 0.2:
            score += 30
            reasons.append("Positive momentum")
        elif momentum > 0:
            score += 20
            reasons.append("Slight upward momentum")
        elif momentum > -0.2:
            score += 10
            reasons.append("Neutral momentum")
        
        # 2. VOLUME ANALYSIS (0-30 points) - More lenient
        vol_ratio = vol['volume_ratio']
        if vol_ratio > 1.5:
            score += 30
            reasons.append("Strong volume spike")
        elif vol_ratio > 1.2:
            score += 25
            reasons.append("Increased volume")
        elif vol_ratio > 1.0:
            score += 15
            reasons.append("Normal volume")
        elif vol_ratio > 0.8:
            score += 10
            reasons.append("Moderate volume")
        
        # 3. TREND SIGNAL (0-20 points)
        if mom['sma_signal'] == 'BULLISH':
            score += 20
            reasons.append("Bullish trend")
        
        # 4. PRICE POSITION (0-10 points)
        try:
            if len(hist) >= 20:
                high_20 = hist['high'].tail(20).max()
                low_20 = hist['low'].tail(20).min()
                current = live['ltp']
                
                if high_20 > low_20:
                    price_position = (current - low_20) / (high_20 - low_20)
                    if price_position > 0.7:
                        score += 10
                        reasons.append("Near 20-period high")
                    elif price_position > 0.5:
                        score += 5
                        reasons.append("Mid-range price")
        except:
            pass
        
        # DECISION LOGIC - Lowered threshold from 60 to 50
        if score >= 50:
            signal = 'BUY'
        else:
            signal = 'HOLD'
        
        sl, tp = self.calculate_stop_loss_take_profit(live['ltp'], atr, signal)
        
        return signal, {
            'score': score,
            'atr': atr,
            'momentum': mom['momentum'],
            'volume_ratio': vol['volume_ratio'],
            'stop_loss': sl,
            'take_profit': tp,
            'reasons': ', '.join(reasons) if reasons else 'No strong signals'
        }

    def execute_trade(self, symbol, signal, live, analysis):
        if signal != 'BUY' or symbol in self.portfolio:
            return
        price = live['ltp']
        qty = int((self.cash * self.max_position_size) / price)
        cost = price * qty
        if self.cash < cost:
            return
        self.cash -= cost
        self.portfolio[symbol] = qty
        self.positions[symbol] = {
            'buy_price': price,
            'qty': qty,
            'stop_loss': analysis['stop_loss'],
            'take_profit': analysis['take_profit']
        }
        self.trade_history.append({
            'symbol': symbol,
            'action': 'BUY',
            'price': price,
            'qty': qty,
            'score': analysis['score'],
            'pnl': None,
            'timestamp': datetime.now().isoformat()
        })
        print(f"✅ BOUGHT {symbol} @ Rs{price:.2f} | Qty: {qty} | Score: {analysis['score']}")

    def check_stop_loss_take_profit(self):
        for s, q in list(self.portfolio.items()):
            live = self.get_live_price(s)
            if not live:
                continue
            p = live['ltp']
            sl = self.positions[s]['stop_loss']
            tp = self.positions[s]['take_profit']
            if p <= sl or p >= tp:
                pnl = (p - self.positions[s]['buy_price']) * q
                self.cash += p * q
                reason = "STOP LOSS" if p <= sl else "TAKE PROFIT"
                self.trade_history.append({
                    'symbol': s,
                    'action': f'EXIT ({reason})',
                    'price': p,
                    'qty': q,
                    'pnl': pnl,
                    'score': None,
                    'timestamp': datetime.now().isoformat()
                })
                print(f"🔔 EXIT {s} @ {p:.2f} | {reason} | P&L: Rs{pnl:.2f}")
                del self.portfolio[s]
                del self.positions[s]

    def auto_trading_loop(self):
        print("🤖 Auto-trading started...")
        while self.is_auto_trading:
            if not self.is_market_open():
                time.sleep(60)
                continue
            for s in list(self.stocks.keys()):
                live = self.get_live_price(s)
                hist = self.get_historical_data(s)
                signal, analysis = self.generate_trading_signal(s, live, hist)
                if signal == 'BUY' and len(self.portfolio) < self.max_positions:
                    self.execute_trade(s, signal, live, analysis)
                time.sleep(1)
            self.check_stop_loss_take_profit()
            time.sleep(self.scan_interval)
        print("⏹️ Auto-trading stopped")

    def start_automated_trading(self):
        if self.is_auto_trading:
            return
        self.is_auto_trading = True
        self.auto_trade_thread = threading.Thread(target=self.auto_trading_loop)
        self.auto_trade_thread.start()

    def stop_automated_trading(self):
        self.is_auto_trading = False

    def square_off_all_positions(self):
        for s, q in list(self.portfolio.items()):
            live = self.get_live_price(s)
            price = live['ltp'] if live else self.positions[s]['buy_price']
            pnl = (price - self.positions[s]['buy_price']) * q
            self.cash += price * q
            self.trade_history.append({
                'symbol': s,
                'action': 'SQUARE_OFF',
                'price': price,
                'qty': q,
                'pnl': pnl,
                'score': None,
                'timestamp': datetime.now().isoformat()
            })
            del self.portfolio[s]
            del self.positions[s]
        print("🔄 All positions squared off.")


# =====================================
#              FLASK API
# =====================================

app = Flask(__name__)

# FIXED CORS Configuration
CORS(app, resources={
    r"/*": {
        "origins": "*",
        "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        "allow_headers": ["Content-Type", "Authorization"],
        "expose_headers": ["Content-Type"],
        "supports_credentials": False,
        "max_age": 3600
    }
})

# Initialize bot
trader = EnhancedUpstoxAutoTrader(
    api_key="f6afac6c-2497-4955-bad0-a320693dd5d9",
    api_secret="ni461dfq4s",
    access_token="eyJ0eXAiOiJKV1QiLCJrZXlfaWQiOiJza192MS4wIiwiYWxnIjoiSFMyNTYifQ.eyJzdWIiOiI0QUNIWEMiLCJqdGkiOiI2OTBkNjg3ODg0OGIyZjE5Zjc0ZGNkMzAiLCJpc011bHRpQ2xpZW50IjpmYWxzZSwiaXNQbHVzUGxhbiI6ZmFsc2UsImlhdCI6MTc2MjQ4NjM5MiwiaXNzIjoidWRhcGktZ2F0ZXdheS1zZXJ2aWNlIiwiZXhwIjoxNzYyNTUyODAwfQ.ZBUv5YbrTqb9wVh_Mqeo2FlYb4tKhwTCdW28KxwX-O4",
    initial_cash=100000
)


@app.route('/')
def home():
    return jsonify({"message": "✅ Upstox Auto Trading Backend Running", "version": "2.0-Enhanced"})


@app.route('/test', methods=['GET'])
def test():
    return jsonify({"connected": trader.test_connection()})


@app.route('/start', methods=['POST'])
def start():
    trader.start_automated_trading()
    return jsonify({"status": "started"})


@app.route('/stop', methods=['POST'])
def stop():
    trader.stop_automated_trading()
    return jsonify({"status": "stopped"})


@app.route('/market-status', methods=['GET'])
def market_status():
    return jsonify({
        "is_open": trader.is_market_open(),
        "start_time": trader.market_start_time,
        "end_time": trader.market_end_time
    })


@app.route('/portfolio', methods=['GET'])
def portfolio():
    total_invested = 0
    total_value = 0
    total_pnl = 0

    for s, pos in trader.positions.items():
        qty = pos['qty']
        buy_price = pos['buy_price']

        try:
            live = trader.get_live_price(s)
            current_price = live['ltp'] if live else buy_price
        except:
            current_price = buy_price

        invested = buy_price * qty
        value = current_price * qty
        pnl = value - invested

        total_invested += invested
        total_value += value
        total_pnl += pnl

    # Calculate realized P&L from trade history
    realized_pnl = sum(
        trade.get('pnl', 0) 
        for trade in trader.trade_history 
        if trade.get('pnl') is not None
    )

    return jsonify({
        "cash": trader.cash,
        "positions": trader.positions,
        "value": trader.cash + total_value,
        "invested": total_invested,
        "unrealized_pnl": total_pnl,  # <-- ADD THIS
        "realized_pnl": realized_pnl,   # <-- ADD THIS
        "total_pnl": total_pnl + realized_pnl,  # <-- ADD THIS
        "pnl_percent": (total_pnl / total_invested * 100) if total_invested > 0 else 0,
        "timestamp": datetime.now().isoformat()
    })




@app.route('/trades', methods=['GET'])
def trades():
    return jsonify(trader.trade_history[-20:])


@app.route('/scan', methods=['GET'])
def scan():
    threading.Thread(target=trader.check_stop_loss_take_profit).start()
    return jsonify({"status": "scan triggered"})


@app.route('/squareoff', methods=['POST'])
def squareoff():
    threading.Thread(target=trader.square_off_all_positions).start()
    return jsonify({"status": "square-off initiated"})


@app.route('/signals', methods=['GET'])
def signals():
    """Return live trading signals for all stocks"""
    signals_data = []
    
    for symbol in trader.stocks.keys():
        live = trader.get_live_price(symbol)
        hist = trader.get_historical_data(symbol)
        
        if live and hist is not None:
            signal, analysis = trader.generate_trading_signal(symbol, live, hist)
            signals_data.append({
                'symbol': symbol,
                'price': live['ltp'],
                'signal': signal,
                'score': analysis.get('score', 0),
                'momentum': analysis.get('momentum', 0),
                'volume_ratio': analysis.get('volume_ratio', 0),
                'stop_loss': analysis.get('stop_loss', 0),
                'take_profit': analysis.get('take_profit', 0),
                'reasons': analysis.get('reasons', 'N/A')
            })
    
    return jsonify(signals_data)


@app.route('/analyze/<symbol>', methods=['GET'])
def analyze(symbol):
    symbol = symbol.upper()
    if symbol not in trader.stocks:
        return jsonify({"error": "invalid symbol"}), 400
    live = trader.get_live_price(symbol)
    hist = trader.get_historical_data(symbol)
    signal, analysis = trader.generate_trading_signal(symbol, live, hist)
    return jsonify({"symbol": symbol, "signal": signal, "analysis": analysis})


if __name__ == "__main__":
    print("🚀 Starting Upstox Auto Trading Backend v2.0 (Enhanced Signals)...")
    print("📍 Backend URL: http://0.0.0.0:8000")
    print("✅ CORS enabled for all origins")
    print("⚡ Enhanced signal generation active")
    print("-" * 60)
    app.run(host="0.0.0.0", port=8000, debug=True, threaded=True)