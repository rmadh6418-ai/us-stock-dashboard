import json
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo
import yfinance as yf

ASIA_TICKERS = {
    '니케이 225': '^N225',
    '대만 가권': '^TWII',
}

TV_MAPPING = {
    '^N225': 'NI225',
    '^TWII': 'TAIEX',
}

def fetch_asia_data():
    items = {}
    for name, ticker in ASIA_TICKERS.items():
        tv_ticker = TV_MAPPING.get(ticker, ticker)
        safe_id = re.sub(r'[^a-zA-Z0-9]', '', tv_ticker)

        try:
            hist = yf.Ticker(ticker).history(period="1y")
            # 장중 마지막 행에 NaN이 들어오는 경우를 방지하기 위해 먼저 결측치 제거
            hist = hist.dropna(subset=['Close'])

            if len(hist) >= 20:
                hist['MA5'] = hist['Close'].rolling(window=5).mean()
                hist['MA20'] = hist['Close'].rolling(window=20).mean()

                close_prices = hist['Close']
                high_prices = hist['High'].dropna()

                current = float(close_prices.iloc[-1])
                prev = float(close_prices.iloc[-2])
                ma5 = float(hist['MA5'].iloc[-1])
                ma20 = float(hist['MA20'].iloc[-1])

                diff = current - prev
                pct = (diff / prev) * 100 if prev != 0 else 0.0
                fifty_two_week_high = float(high_prices.max()) if len(high_prices) > 0 else float(close_prices.max())
                near_52w_high = bool(current >= (fifty_two_week_high * 0.97))

                if current >= ma5 and ma5 >= ma20:
                    trend = "상승추세"
                elif current < ma5 and ma5 < ma20:
                    trend = "하락추세"
                else:
                    trend = "횡보/혼조"

                # 1년 스파크라인 좌표 계산
                min_val = float(close_prices.min())
                max_val = float(close_prices.max())
                val_range = max_val - min_val if max_val != min_val else 1.0
                n = len(close_prices)

                pts = []
                for i, val in enumerate(close_prices):
                    x = (i / (n - 1)) * 100
                    y = 95 - ((float(val) - min_val) / val_range) * 90
                    pts.append(f"{x:.2f},{y:.2f}")

                min_idx = int(close_prices.argmin())
                max_idx = int(close_prices.argmax())

                min_x = round((min_idx / (n - 1)) * 100, 2)
                min_y = round(95 - ((float(close_prices.iloc[min_idx]) - min_val) / val_range) * 90, 2)
                max_x = round((max_idx / (n - 1)) * 100, 2)
                max_y = round(95 - ((float(close_prices.iloc[max_idx]) - min_val) / val_range) * 90, 2)

                items[name] = {
                    'value': current,
                    'diff': diff,
                    'pct': pct,
                    'near_52w_high': near_52w_high,
                    'ticker': tv_ticker,
                    'trend': trend,
                    'sparkline': " ".join(pts),
                    'safe_id': safe_id,
                    'min_x': min_x,
                    'min_y': min_y,
                    'max_x': max_x,
                    'max_y': max_y,
                    'min_val': min_val,
                    'max_val': max_val,
                }
                continue
        except Exception as e:
            print(f"{name} 수집 오류:", e)

        items[name] = {
            'value': "N/A",
            'diff': 0,
            'pct': 0,
            'near_52w_high': False,
            'ticker': tv_ticker,
            'trend': "알 수 없음",
            'safe_id': safe_id,
        }

    now_kst = datetime.now(ZoneInfo("Asia/Seoul"))
    return {
        'updated_ts': int(time.time()),
        'updated_kst': now_kst.strftime('%m/%d %H:%M'),
        'items': items,
    }

if __name__ == "__main__":
    result = fetch_asia_data()
    with open("asia_data.json", "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print("asia_data.json 업데이트 완료:", result['updated_kst'])
