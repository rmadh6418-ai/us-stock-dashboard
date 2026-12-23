import flask
from flask import Flask, render_template_string
import yfinance as yf
import pandas as pd
import requests
import feedparser
import pandas_datareader.data as web
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import ssl
import io
import time
import cloudscraper
import google.generativeai as genai
import os
import xml.etree.ElementTree as ET
import re
import concurrent.futures
import sys
from urllib.parse import quote

# 뉴스 본문 스크래핑을 위한 라이브러리
try:
    from bs4 import BeautifulSoup
except ImportError:
    pass

# --- SSL 우회 및 클라우드스크래퍼 설정 ---
try:
    _create_unverified_https_context = ssl._create_unverified_context
except AttributeError:
    pass
else:
    ssl._create_default_https_context = _create_unverified_https_context

# CNN, 경제지표 전용 스크래퍼
scraper = cloudscraper.create_scraper(
    browser={
        'browser': 'chrome',
        'platform': 'windows',
        'desktop': True
    }
)
app = Flask(__name__)

# --- [ 데이터 수집 함수 ] ---
# EWY(코스피 야간)도 실시간 메타/분봉 조회 대상에 포함
INTRADAY_TICKERS = {'^N225', '^TWII', 'EWY'}


def _safe_zoneinfo(tz_name):
    try:
        if tz_name:
            return ZoneInfo(tz_name)
    except Exception:
        pass
    return ZoneInfo("Asia/Seoul")


def _fetch_yahoo_chart_json(ticker, range_str="1y", interval_str="1d"):
    """Yahoo Finance v8 Chart API 직접 호출 (query1 -> query2 자동 백업)"""
    encoded = quote(ticker, safe='')
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "application/json",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache"
    }
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        url = f"https://{host}/v8/finance/chart/{encoded}?range={range_str}&interval={interval_str}"
        try:
            res = requests.get(url, headers=headers, timeout=10)
            if res.status_code == 200:
                payload = res.json()
                results = (payload.get("chart") or {}).get("result") or []
                if results:
                    return results[0]
        except Exception as e:
            print(f"[Yahoo v8 API {host} 오류 - {ticker}] {e}")
    return None


def _get_1y_history_lists(ticker):
    """
    1년 일봉 종가/고가 리스트, 마지막 거래일(date), 거래소 타임존 반환.
    1순위: Yahoo v8 Chart API 직접 호출 (meta.regularMarketPrice로 일봉 지연 자동 보정)
    2순위: yfinance 백업
    """
    # 1순위: Yahoo v8 Chart API
    res = _fetch_yahoo_chart_json(ticker, range_str="1y", interval_str="1d")
    if res:
        meta = res.get("meta") or {}
        tz_name = meta.get("exchangeTimezoneName") or "Asia/Seoul"
        tz_obj = _safe_zoneinfo(tz_name)
        timestamps = res.get("timestamp") or []
        quote_list = (res.get("indicators") or {}).get("quote") or []
        if quote_list:
            closes = quote_list[0].get("close") or []
            highs = quote_list[0].get("high") or []
            close_vals = []
            high_vals = []
            last_ts = None

            for i, c in enumerate(closes):
                if c is not None and pd.notna(c):
                    c_val = float(c)
                    h_raw = highs[i] if i < len(highs) else None
                    h_val = float(h_raw) if (h_raw is not None and pd.notna(h_raw)) else c_val
                    close_vals.append(c_val)
                    high_vals.append(h_val)
                    if i < len(timestamps) and timestamps[i] is not None:
                        last_ts = int(timestamps[i])

            if len(close_vals) >= 20:
                last_hist_date = (
                    datetime.fromtimestamp(last_ts, tz=tz_obj).date()
                    if last_ts is not None else None
                )

                # ETF(EWY 등)의 1d 일봉 배열 반영이 지연될 때 meta.regularMarketPrice로 자동 보정
                rmp = meta.get("regularMarketPrice")
                rmt = meta.get("regularMarketTime")
                if rmp is not None and pd.notna(rmp) and float(rmp) > 0 and rmt is not None and pd.notna(rmt):
                    rmp_val = float(rmp)
                    rmt_date = datetime.fromtimestamp(int(rmt), tz=tz_obj).date()
                    if last_hist_date is None or rmt_date > last_hist_date:
                        close_vals.append(rmp_val)
                        high_vals.append(rmp_val)
                        last_hist_date = rmt_date
                    elif rmt_date == last_hist_date:
                        close_vals[-1] = rmp_val
                        high_vals[-1] = max(high_vals[-1], rmp_val)

                return close_vals, high_vals, last_hist_date, tz_name

    # 2순위: yfinance 백업 (Yahoo v8과 동일하게 미조정 실제 체결가 사용)
    try:
        hist = yf.Ticker(ticker).history(period="1y", interval="1d", auto_adjust=False)
        if hist is not None and not hist.empty and 'Close' in hist.columns:
            hist = hist.dropna(subset=['Close'])
            if len(hist) >= 20:
                close_vals = [float(v) for v in hist['Close'].tolist()]
                high_raw = hist['High'].tolist() if 'High' in hist.columns else close_vals
                high_vals = [
                    float(h) if (h is not None and pd.notna(h)) else c
                    for c, h in zip(close_vals, high_raw)
                ]
                last_idx = hist.index[-1]
                last_hist_date = last_idx.date()
                tz_name = str(hist.index.tz) if getattr(hist.index, 'tz', None) is not None else "Asia/Seoul"
                return close_vals, high_vals, last_hist_date, tz_name
    except Exception as e:
        print(f"[yfinance 1y 백업 오류 - {ticker}] {e}")

    return None, None, None, "Asia/Seoul"


def fetch_realtime_quote(ticker, tz_name="Asia/Seoul"):
    """
    장중/마감 직후 정확한 현재가·거래일·반영시각(KST)·공식 전일종가 조회.
    1순위: Yahoo v8 Chart API (range=1d, interval=5m) 메타데이터 + 5분봉 최신값 교차검증
    2순위: yfinance 5일 5분봉 백업
    """
    live_price = None
    live_date = None
    updated_kst = None
    official_prev_close = None
    live_ts_epoch = None

    # 1순위: Yahoo v8 Chart API (range=1d)
    res = _fetch_yahoo_chart_json(ticker, range_str="1d", interval_str="5m")
    if res:
        meta = res.get("meta") or {}
        tz_str = meta.get("exchangeTimezoneName") or tz_name
        tz_obj = _safe_zoneinfo(tz_str)

        rmp = meta.get("regularMarketPrice")
        rmt = meta.get("regularMarketTime")
        if rmp is not None and pd.notna(rmp) and float(rmp) > 0:
            live_price = float(rmp)
        if rmt is not None and pd.notna(rmt):
            live_ts_epoch = int(rmt)
            live_date = datetime.fromtimestamp(live_ts_epoch, tz=tz_obj).date()
            updated_kst = datetime.fromtimestamp(live_ts_epoch, tz=ZoneInfo("Asia/Seoul")).strftime("%m/%d %H:%M")

        # range=1d 요청에서 chartPreviousClose는 직전 거래일 공식 종가
        prev_cand = meta.get("previousClose")
        if prev_cand is None or not pd.notna(prev_cand):
            prev_cand = meta.get("chartPreviousClose")
        if prev_cand is not None and pd.notna(prev_cand) and float(prev_cand) > 0:
            official_prev_close = float(prev_cand)

        # 5분봉 배열의 마지막 유효값이 메타보다 최신이거나 메타가 비어 있으면 보정
        timestamps = res.get("timestamp") or []
        quote_list = (res.get("indicators") or {}).get("quote") or []
        if quote_list:
            closes = quote_list[0].get("close") or []
            for i in range(len(closes) - 1, -1, -1):
                c = closes[i]
                if c is not None and pd.notna(c) and float(c) > 0:
                    bar_ts = int(timestamps[i]) if (i < len(timestamps) and timestamps[i] is not None) else None
                    if live_price is None or (bar_ts is not None and (live_ts_epoch is None or bar_ts > live_ts_epoch)):
                        live_price = float(c)
                        if bar_ts is not None:
                            live_ts_epoch = bar_ts
                            live_date = datetime.fromtimestamp(bar_ts, tz=tz_obj).date()
                            updated_kst = datetime.fromtimestamp(bar_ts, tz=ZoneInfo("Asia/Seoul")).strftime("%m/%d %H:%M")
                    break

    # 2순위: yfinance 5분봉 백업
    if live_price is None or official_prev_close is None:
        try:
            intra = yf.Ticker(ticker).history(period="5d", interval="5m", prepost=False)
            if intra is not None and not intra.empty and 'Close' in intra.columns:
                c5 = intra['Close'].dropna()
                if len(c5) > 0:
                    tz_obj = _safe_zoneinfo(tz_name)
                    if live_price is None:
                        live_price = float(c5.iloc[-1])
                        ts_epoch = int(c5.index[-1].timestamp())
                        live_date = datetime.fromtimestamp(ts_epoch, tz=tz_obj).date()
                        updated_kst = datetime.fromtimestamp(ts_epoch, tz=ZoneInfo("Asia/Seoul")).strftime("%m/%d %H:%M")
                    if official_prev_close is None:
                        c5_idx = c5.index.tz_convert(tz_obj) if getattr(c5.index, 'tz', None) is not None else c5.index
                        daily_last = c5.groupby(c5_idx.date).last()
                        if len(daily_last) >= 2:
                            official_prev_close = float(daily_last.iloc[-2])
        except Exception as e:
            print(f"[yfinance 5m 백업 오류 - {ticker}] {e}")

    return live_price, live_date, updated_kst, official_prev_close


def fetch_yfinance_data(tickers, use_intraday=False):
    data = {}
    tv_mapping = {
        '^GSPC': 'SPX', '^DJI': 'DJI', '^NDX': 'NDX', '^SOX': 'SOX', '^NBI': 'NBI',
        'DX-Y.NYB': 'DXY', '^TNX': 'US10Y', '^TYX': 'US30Y', '^VIX': 'VIX',
        'CL=F': 'USOIL', 'BZ=F': 'UKOIL', 'KRW=X': 'USDKRW', 'JPY=X': 'USDJPY',
        '^N225': 'NI225', '^TWII': 'TWSE%3ATAIEX', 'EWY': 'EWY'
    }
    for name, ticker in tickers.items():
        tv_ticker = tv_mapping.get(ticker, ticker)
        safe_id = re.sub(r'[^a-zA-Z0-9]', '', tv_ticker)

        try:
            close_vals, high_vals, last_hist_date, tz_name = _get_1y_history_lists(ticker)

            if close_vals is not None and len(close_vals) >= 20:
                updated_kst = None
                official_prev_close = None
                live_price = None

                if ticker in INTRADAY_TICKERS or use_intraday:
                    live_price, live_date, updated_kst, official_prev_close = fetch_realtime_quote(ticker, tz_name)
                    if live_price is not None:
                        if live_date is not None and last_hist_date is not None:
                            if live_date > last_hist_date:
                                close_vals.append(live_price)
                            elif live_date == last_hist_date:
                                close_vals[-1] = live_price
                            else:
                                # 실시간 응답이 일봉보다 오래된 경우 덮어쓰지 않음
                                live_price = None
                                official_prev_close = None
                        else:
                            if official_prev_close and abs(close_vals[-1] - official_prev_close) < 1e-2:
                                close_vals.append(live_price)
                            else:
                                close_vals[-1] = live_price

                        if live_price is not None and updated_kst is None:
                            updated_kst = datetime.now(ZoneInfo("Asia/Seoul")).strftime("%m/%d %H:%M")

                close_series = pd.Series(close_vals, dtype=float)
                ma5 = float(close_series.rolling(window=5).mean().iloc[-1])
                ma20 = float(close_series.rolling(window=20).mean().iloc[-1])

                current = float(live_price) if live_price is not None else float(close_vals[-1])
                prev = float(official_prev_close) if official_prev_close is not None else float(close_vals[-2])

                diff = current - prev
                pct = (diff / prev) * 100 if prev != 0 else 0
                fifty_two_week_high = max(max(high_vals), current)
                near_52w_high = current >= (fifty_two_week_high * 0.97)

                if current >= ma5 and ma5 >= ma20:
                    trend = "상승추세"
                elif current < ma5 and ma5 < ma20:
                    trend = "하락추세"
                else:
                    trend = "횡보/혼조"

                # 1년(전체 거래일) 미니 차트 좌표 변환
                min_val = min(close_vals)
                max_val = max(close_vals)
                val_range = max_val - min_val if max_val != min_val else 1
                n = len(close_vals)
                pts = []
                for i, val in enumerate(close_vals):
                    x = (i / (n - 1)) * 100
                    y = 95 - ((val - min_val) / val_range) * 90
                    pts.append(f"{x},{y:.2f}")
                sparkline_points = " ".join(pts)

                min_idx = close_vals.index(min_val)
                max_idx = close_vals.index(max_val)

                min_x = (min_idx / (n - 1)) * 100
                min_y = 95 - ((close_vals[min_idx] - min_val) / val_range) * 90

                max_x = (max_idx / (n - 1)) * 100
                max_y = 95 - ((close_vals[max_idx] - min_val) / val_range) * 90

                data[name] = {
                    'value': current, 'diff': diff, 'pct': pct,
                    'near_52w_high': near_52w_high, 'ticker': tv_ticker,
                    'trend': trend, 'sparkline': sparkline_points, 'safe_id': safe_id,
                    'min_x': min_x, 'min_y': min_y, 'max_x': max_x, 'max_y': max_y,
                    'min_val': float(min_val), 'max_val': float(max_val),
                    'updated_kst': updated_kst
                }
                continue

            print(f"[{name}({ticker})] 1년 데이터 부족으로 조회 불가 처리")
            data[name] = {'value': "N/A", 'diff': 0, 'pct': 0, 'near_52w_high': False, 'ticker': tv_ticker, 'trend': "알 수 없음", 'safe_id': safe_id}
        except Exception as e:
            print(f"[{name}({ticker})] 데이터 수집 예외 발생: {e}")
            data[name] = {'value': "N/A", 'diff': 0, 'pct': 0, 'near_52w_high': False, 'ticker': tv_ticker, 'trend': "알 수 없음", 'safe_id': safe_id}
    return data


def get_fear_and_greed():
    url = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
        "Origin": "https://edition.cnn.com",
        "Referer": "https://edition.cnn.com/",
        "Sec-Ch-Ua": '"Chromium";v="122", "Not(A:Brand";v="24", "Google Chrome";v="122"',
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": '"Windows"',
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "cross-site"
    }
    try:
        res = scraper.get(url, headers=headers, timeout=10)
        if res.status_code == 200:
            data = res.json()
            score = data['fear_and_greed']['score']
            prev = data['fear_and_greed']['previous_close']
            diff = score - prev
            pct = (diff / prev) * 100 if prev != 0 else 0
            return {'value': score, 'diff': diff, 'pct': pct, 'rating': data['fear_and_greed']['rating']}
        return None
    except:
        return None


def get_silver_don_price():
    try:
        si = yf.Ticker("SI=F").history(period="5d")['Close'].dropna()
        krw = yf.Ticker("KRW=X").history(period="5d")['Close'].dropna()
        if len(si) >= 2 and len(krw) >= 2:
            usd_current = float(si.iloc[-1])
            current = (usd_current / 31.1034768) * 3.75 * float(krw.iloc[-1])
            prev = (float(si.iloc[-2]) / 31.1034768) * 3.75 * float(krw.iloc[-2])
            diff = current - prev
            pct = (diff / prev) * 100 if prev != 0 else 0
            return {'value': int(current), 'diff': int(diff), 'pct': pct, 'ticker': 'XAGUSD', 'usd_value': usd_current, 'unit': 'oz'}
        return {'value': "N/A", 'diff': 0, 'pct': 0, 'ticker': 'XAGUSD'}
    except:
        return {'value': "N/A", 'diff': 0, 'pct': 0, 'ticker': 'XAGUSD'}


def get_gold_don_price():
    try:
        gc = yf.Ticker("GC=F").history(period="5d")['Close'].dropna()
        krw = yf.Ticker("KRW=X").history(period="5d")['Close'].dropna()
        if len(gc) >= 2 and len(krw) >= 2:
            usd_current = float(gc.iloc[-1])
            current = (usd_current / 31.1034768) * 3.75 * float(krw.iloc[-1])
            prev = (float(gc.iloc[-2]) / 31.1034768) * 3.75 * float(krw.iloc[-2])
            diff = current - prev
            pct = (diff / prev) * 100 if prev != 0 else 0
            return {'value': int(current), 'diff': int(diff), 'pct': pct, 'ticker': 'XAUUSD', 'usd_value': usd_current, 'unit': 'oz'}
        return {'value': "N/A", 'diff': 0, 'pct': 0, 'ticker': 'XAUUSD'}
    except:
        return {'value': "N/A", 'diff': 0, 'pct': 0, 'ticker': 'XAUUSD'}


def get_copper_krw_price(use_intraday=True):
    try:
        usd_current = None
        usd_prev = None
        krw_current = None
        krw_prev = None
        updated_kst = None

        if use_intraday:
            hg_live, _, hg_kst, hg_prev = fetch_realtime_quote("HG=F", "America/New_York")
            krw_live, _, krw_kst, krw_prev_q = fetch_realtime_quote("KRW=X", "Asia/Seoul")
            if hg_live is not None:
                usd_current = hg_live
                updated_kst = hg_kst
            if hg_prev is not None:
                usd_prev = hg_prev
            if krw_live is not None:
                krw_current = krw_live
                if updated_kst is None:
                    updated_kst = krw_kst
            if krw_prev_q is not None:
                krw_prev = krw_prev_q

        if usd_current is None or usd_prev is None:
            hg = yf.Ticker("HG=F").history(period="5d")['Close'].dropna()
            if len(hg) >= 2:
                if usd_current is None:
                    usd_current = float(hg.iloc[-1])
                if usd_prev is None:
                    usd_prev = float(hg.iloc[-2])

        if krw_current is None or krw_prev is None:
            krw = yf.Ticker("KRW=X").history(period="5d")['Close'].dropna()
            if len(krw) >= 2:
                if krw_current is None:
                    krw_current = float(krw.iloc[-1])
                if krw_prev is None:
                    krw_prev = float(krw.iloc[-2])

        if usd_current is not None and usd_prev is not None and krw_current is not None and krw_prev is not None:
            current = usd_current * krw_current
            prev = usd_prev * krw_prev
            diff = current - prev
            pct = (diff / prev) * 100 if prev != 0 else 0
            if use_intraday and updated_kst is None:
                updated_kst = datetime.now(ZoneInfo("Asia/Seoul")).strftime("%m/%d %H:%M")
            return {
                'value': int(current), 'diff': int(diff), 'pct': pct,
                'ticker': 'HG1!', 'usd_value': usd_current, 'unit': 'lb',
                'updated_kst': updated_kst
            }
        return {'value': "N/A", 'diff': 0, 'pct': 0, 'ticker': 'HG1!'}
    except Exception as e:
        print(f"[구리 조회 오류] {e}")
        return {'value': "N/A", 'diff': 0, 'pct': 0, 'ticker': 'HG1!'}


def get_fed_liquidity():
    end = datetime.today()
    start = end - timedelta(days=60)
    try:
        df = web.DataReader(['WALCL', 'WTREGEN', 'RRPONTSYD', 'WRESBAL'], 'fred', start, end).ffill().dropna()
        df.columns = ['Total Assets', 'TGA', 'Reverse Repo', 'Bank Reserves']
        df['Reverse Repo'] = df['Reverse Repo'] * 1000
        df['Net Liquidity'] = df['Total Assets'] - df['TGA'] - df['Reverse Repo']
        current, prev = df.iloc[-1], df.iloc[-2]
        result = {}
        for col in df.columns:
            diff = current[col] - prev[col]
            pct = (diff / prev[col]) * 100 if prev[col] != 0 else 0
            result[col] = {'value': current[col], 'diff': diff, 'pct': pct}
        return result
    except:
        return None


def process_single_news(item):
    try:
        dt = datetime.strptime(item.published, '%a, %d %b %Y %H:%M:%S %Z')
        date_str = dt.strftime('%Y-%m-%d %H:%M')
    except:
        date_str = ""

    content_preview = ""

    if hasattr(item, 'summary'):
        content_preview = re.sub('<[^<]+>', '', item.summary)

    try:
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
        res = requests.get(item.link, headers=headers, timeout=1.5, allow_redirects=True)
        if res.status_code == 200:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(res.content, 'html.parser')
            paragraphs = soup.find_all('p')
            raw_text = " ".join([p.get_text(strip=True) for p in paragraphs if len(p.get_text(strip=True)) > 20])
            if raw_text:
                content_preview = raw_text[:800]
    except:
        pass

    content_preview = content_preview.replace('"', "'").replace('\n', ' ')
    return {'title': item.title, 'link': item.link, 'date': date_str, 'content': content_preview}


def get_google_news():
    url = "https://news.google.com/rss/search?q=미국+증시+OR+연준+OR+빅테크+OR+환율&hl=ko&gl=KR&ceid=KR:ko"
    try:
        feed = feedparser.parse(url)
        items = feed.entries[:15]
        with concurrent.futures.ThreadPoolExecutor(max_workers=15) as executor:
            news = list(executor.map(process_single_news, items))
        return news
    except Exception as e:
        print("News Fetch Error:", e)
        return []


def get_economic_calendar():
    url = "https://nfs.faireconomy.media/ff_calendar_thisweek.xml"
    def translate_title(text):
        dic = {
            "Core": "근원", "Prelim": "잠정", "Advance": "예비", "Final": "확정", "m/m": "(전월대비)", "y/y": "(전년동기대비)", "q/q": "(전분기대비)",
            "Fed Chair Powell Speaks": "파월 연준 의장 연설", "FOMC Statement": "FOMC 성명서", "Federal Funds Rate": "미국 기준금리 결정",
            "Unemployment Claims": "신규 실업수당 청구건수", "Non-Farm Employment Change": "비농업 고용지수", "Unemployment Rate": "실업률",
            "CPI": "소비자물가지수(CPI)", "PPI": "생산자물가지수(PPI)", "Retail Sales": "소매판매", "Manufacturing PMI": "제조업 PMI",
            "GDP": "국내총생산(GDP)", "PCE Price Index": "PCE 물가지수", "Average Hourly Earnings": "평균 시간당 임금"
        }
        for eng, kor in dic.items(): text = text.replace(eng, kor)
        return text.replace("  ", " ").strip()
    try:
        res = scraper.get(url, timeout=10)
        root = ET.fromstring(res.content)
        events = []
        for event in root.findall('event'):
            country, impact = event.find('country'), event.find('impact')
            if country is not None and country.text is not None and 'USD' in country.text:
                imp = impact.text.strip() if impact is not None and impact.text else ""
                if imp in ['High', 'Medium']:
                    title_eng, date_str, time_str = event.find('title').text, event.find('date').text, event.find('time').text
                    try:
                        if 'am' in time_str.lower() or 'pm' in time_str.lower():
                            utc_dt = datetime.strptime(f"{date_str} {time_str}", "%m-%d-%Y %I:%M%p").replace(tzinfo=ZoneInfo("UTC"))
                            kst_dt = utc_dt.astimezone(ZoneInfo("Asia/Seoul"))
                            kst_date, kst_time = kst_dt.strftime("%m월 %d일"), f"{'오전' if kst_dt.hour < 12 else '오후'} {kst_dt.hour % 12 or 12}:{kst_dt.minute:02d}"
                        else:
                            kst_date, kst_time = date_str, ("종일" if "all day" in time_str.lower() else "시간 미정")
                    except:
                        kst_date, kst_time = date_str, time_str
                    icon = "🔴" if imp == 'High' else "🟡"
                    events.append({"title": f"{icon} [{kst_date} {kst_time}] {translate_title(title_eng)}"})
        return events if events else [{"title": "이번 주 남은 주요 달러(USD) 지표가 없습니다."}]
    except Exception as e:
        return [{"title": f"⚠️ 데이터를 불러오지 못했습니다. (원인: {str(e)})"}]


def get_ai_summary(data):
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key: return "🤖 AI 요약을 위한 API 키가 설정되지 않았습니다."
    try:
        genai.configure(api_key=api_key)
        today_str = datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y년 %m월 %d일")

        fed_net = f"{int(data['fed']['Net Liquidity']['value']):,} 백만 달러" if data.get('fed') else "조회 불가"
        fed_rrp = f"{int(data['fed']['Reverse Repo']['value']):,} 백만 달러" if data.get('fed') else "조회 불가"
        fed_tga = f"{int(data['fed']['TGA']['value']):,} 백만 달러" if data.get('fed') else "조회 불가"
        cnn_score = f"{int(data['cnn']['value'])} ({data['cnn'].get('rating', '')})" if data.get('cnn') else "조회 불가"

        indices_trend_info = "\n".join([f"  - {k}: {v.get('value')} (차트 추세: {v.get('trend', '알 수 없음')})" for k, v in data['indices'].items() if isinstance(v, dict) and v.get('value') != "N/A"])

        prompt = f"""
        [분석 기준 날짜: {today_str}]
        당신은 전세계 0.1% 거시경제 및 금융 애널리스트입니다. 아래 제공된 간밤의 미국 증시 데이터(지수값 및 차트 추세 포함), 전세계 매크로 데이터, 경제지표, 국제유가를 심층 분석하여, 한국 증시 개장을 준비하는 투자자를 위한 핵심 시장 전망 도출해주세요.

        [★엄격한 작성 규칙 - 할루시네이션(정보 왜곡) 절대 금지★]
1. 오직 제공된 [오늘의 데이터] 및 경제지표, 뉴스 그리고 당신(AI)이 가지고 있는 최신 정보 기반으로 사실 관계를 확인하여 작성할 것.
2. 지수의 '차트 추세(상승추세, 하락추세, 횡보)' 데이터를 반드시 참고하여 현재 시장이 기술적으로 어떤 위치에 있는지 진단에 포함시킬 것.
3. 마크다운 특수기호(*, #, -, _ 등) 단 하나도 사용하지 말고 오직 줄바꿈과 번호 매기기(1., 2. 등)만 활용할 것.
4. 데이터를 기반으로 한국 증시에 어떤 영향이 있을지 근거를 제시하고 앞으로의 주가 향방을 작성할 것.
        
        [오늘의 데이터]
        <주요 지수 및 차트 추세>
        {indices_trend_info}
        <매크로 지표>
        미국채 10년물 금리: {data['macros'].get('미국채 10년물', {}).get('value')}%
        원달러 환율: {data['macros'].get('원/달러 환율', {}).get('value')}원
        VIX 지수: {data['macros'].get('빅스(VIX)', {}).get('value')}
        CNN 공포탐욕지수: {cnn_score}
        WTI유: {data['commodities'].get('WTI유', {}).get('value')}달러
        연준 순유동성: {fed_net}
        역레포(RRP) 잔액: {fed_rrp}
        TGA 잔액: {fed_tga}
        """

        for model_name in ['gemini-3.6-flash', 'gemini-3.5-flash-lite', 'gemini-3.1-flash-lite', 'gemini-3-flash']:
            try:
                response = genai.GenerativeModel(model_name).generate_content(prompt)
                clean_text = response.text.replace('*', '').replace('#', '').replace('_', '').replace('+', '').replace('-', '')
                clean_text = re.sub(r'\n\s*\n', '\n\n', clean_text)
                return clean_text.strip()
            except:
                time.sleep(2)
        return "⚠️ AI 분석 실패"
    except:
        return "⚠️ AI 설정 중 오류 발생"


CACHE = {}


def get_dashboard_data():
    if 'data' in CACHE and time.time() - CACHE['time'] < 600: return CACHE['data']
    data = {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=20) as executor:
        f_indices = executor.submit(fetch_yfinance_data, {'S&P 500': '^GSPC', '다우존스': '^DJI', '나스닥 100': '^NDX', '필라델피아 반도체': '^SOX', '나스닥 생명공학': '^NBI', '니케이 225': '^N225', '대만 가권': '^TWII', '코스피 야간선물': 'EWY'})
        f_macros = executor.submit(fetch_yfinance_data, {'달러 인덱스': 'DX-Y.NYB', '원/달러 환율': 'KRW=X', '엔/달러 환율': 'JPY=X', '미국채 10년물': '^TNX', '미국채 30년물': '^TYX', '빅스(VIX)': '^VIX'})
        f_cnn = executor.submit(get_fear_and_greed)
        f_comm = executor.submit(fetch_yfinance_data, {'WTI유': 'CL=F', '브렌트유': 'BZ=F'})
        f_cop = executor.submit(get_copper_krw_price)
        f_sil = executor.submit(get_silver_don_price)
        f_gol = executor.submit(get_gold_don_price)
        f_fed = executor.submit(get_fed_liquidity)
        f_tech = executor.submit(fetch_yfinance_data, {'Apple': 'AAPL', 'Microsoft': 'MSFT', 'Alphabet': 'GOOGL', 'Amazon': 'AMZN', 'Meta': 'META', 'Oracle': 'ORCL', '크라우드스트라이크': 'CRWD', '클라우드플레어': 'NET', '세일스포스': 'CRM', '팔로알토 네트웍스': 'PANW', '앱러빈': 'APP', '넷플릭스': 'NFLX'})
        f_semi = executor.submit(fetch_yfinance_data, {'NVIDIA': 'NVDA', 'AMD': 'AMD', 'TSMC': 'TSM', 'Micron': 'MU', '인텔': 'INTC', '퀄컴': 'QCOM', '브로드컴': 'AVGO', 'ASML': 'ASML', '램리서치': 'LRCX', 'Palantir': 'PLTR', '템퍼스 AI': 'TEM', '웨스턴디지털': 'WDC', '셀레스티카': 'CLS', '델테크놀로지': 'DELL'})
        f_ener = executor.submit(fetch_yfinance_data, {'엑슨모빌': 'XOM', '셰브론': 'CVX', 'GE버노바': 'GEV', '뉴스케일파워': 'SMR', '오클로': 'OKLO', 'T1에너지': 'TE', '비스트라 에너지': 'VST', '블룸에너지': 'BE', 'BWX 테크놀로지스': 'BWXT', '버티브홀딩스': 'VRT', '콴타서비시스': 'PWR', '카메코': 'CCJ', '파월 인더스트리스': 'POWL', '마스텍': 'MTZ'})
        f_heal = executor.submit(fetch_yfinance_data, {'Eli Lilly': 'LLY', '화이자': 'PFE', '존슨앤드존슨': 'JNJ', '유나이티드헬스': 'UNH', '모더나': 'MRNA', '암젠': 'AMGN'})
        f_spac = executor.submit(fetch_yfinance_data, {'Tesla': 'TSLA', '스페이스X': 'SPCX', '로켓랩': 'RKLB', 'GE에어로스페이스': 'GE'})
        f_fina = executor.submit(fetch_yfinance_data, {'JP모건': 'JPM', '뱅크오브아메리카': 'BAC', '웰스파고': 'WFC', '모건스탠리': 'MS', '찰스슈왑': 'SCHW', '비자': 'V', '마스터카드': 'MA', '버크셔해서웨이': 'BRK-B', '블랙록': 'BLK', 'KKR & CO': 'KKR'})
        f_cons = executor.submit(fetch_yfinance_data, {'월마트': 'WMT', '코스트코': 'COST', '코카콜라': 'KO', '펩시코': 'PEP', '맥도날드': 'MCD'})
        f_news = executor.submit(get_google_news)
        f_cale = executor.submit(get_economic_calendar)

        data['indices'] = f_indices.result()
        data['macros'] = f_macros.result()
        data['cnn'] = f_cnn.result()
        data['commodities'] = f_comm.result()
        data['copper'] = f_cop.result()
        data['silver'] = f_sil.result()
        data['gold'] = f_gol.result()
        data['fed'] = f_fed.result()
        data['tech_soft'] = f_tech.result()
        data['semi_ai'] = f_semi.result()
        data['energy_infra'] = f_ener.result()
        data['health'] = f_heal.result()
        data['space_mobility'] = f_spac.result()
        data['finance'] = f_fina.result()
        data['consumer'] = f_cons.result()
        data['news'] = f_news.result()
        data['calendar'] = f_cale.result()

    data['ai_summary'] = get_ai_summary(data)
    CACHE['data'], CACHE['time'] = data, time.time()
    return data


HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="ko">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
    <title>실시간 미국 증시 대시보드</title>
    <meta name="theme-color" content="#f3f4f6">
    <link rel="stylesheet" as="style" crossorigin href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/static/pretendard.min.css" />
    <style>
        body { font-family: 'Pretendard', sans-serif; background-color: #f3f4f6; color: #1f2937; margin: 0; padding: 10px; padding-bottom: env(safe-area-inset-bottom); }
        .container { max-width: 1600px; margin: 0 auto; padding: 10px; }
        
        .header-wrapper { display: flex; justify-content: space-between; align-items: center; margin: 20px 0 30px 0; position: relative; }
        .header-title { font-size: 2.2rem; font-weight: 900; margin: 0; text-align: center; flex: 1; }
        .refresh-btn { padding: 10px 16px; background-color: #3b82f6; color: white; border: none; border-radius: 8px; font-weight: bold; cursor: pointer; box-shadow: 0 4px 6px -1px rgba(0,0,0,0.1); transition: background 0.2s; position: absolute; right: 0; display: flex; align-items: center; gap: 6px; }
        .refresh-btn:hover { background-color: #2563eb; }
        
        .section-title { font-size: 1.5rem; font-weight: 800; border-left: 6px solid #3b82f6; padding-left: 12px; margin: 30px 0 15px 0; }
        .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); gap: 15px; align-items: stretch; }
        
        .card-link { text-decoration: none; color: inherit; display: block; height: 100%; }
        .card { background: #ffffff; border-radius: 12px; padding: 20px; box-shadow: 0 4px 6px -1px rgba(0,0,0,0.1); text-align: center; height: 100%; box-sizing: border-box; border: 2px solid transparent; transition: transform 0.2s ease; display: flex; flex-direction: column; justify-content: center;}
        .card-link:hover .card { transform: translateY(-4px); box-shadow: 0 10px 15px -3px rgba(0,0,0,0.1); border-color: #3b82f6; }
        .card-label { font-size: 1.1rem; font-weight: 700; color: #4b5563; margin-bottom: 8px; }
        .card-value { font-size: 2.1rem; font-weight: 900; margin-bottom: 5px; }
        .card-delta { font-size: 1.1rem; font-weight: 700; display: flex; justify-content: center; gap: 5px; }
        .up { color: #dc2626; } .down { color: #2563eb; } .flat { color: #6b7280; }
        .trend-badge { font-size: 0.95rem; font-weight: 600; padding: 4px 8px; background: #f1f5f9; border-radius: 6px; display: inline-block; margin-top: 10px; color: #475569; }
        
        .list-box { background: #ffffff; border-radius: 12px; padding: 20px; box-shadow: 0 4px 6px -1px rgba(0,0,0,0.1); }
        
        .news-container { max-height: 450px; overflow-y: auto; padding-right: 10px; }
        .news-container::-webkit-scrollbar { width: 8px; }
        .news-container::-webkit-scrollbar-track { background: #f1f5f9; border-radius: 4px; }
        .news-container::-webkit-scrollbar-thumb { background-color: #cbd5e1; border-radius: 4px; }
        
        .news-item { margin-bottom: 15px; font-size: 1.1rem; font-weight: 600; padding-bottom: 10px; border-bottom: 1px dashed #e2e8f0; }
        .news-item:last-child { border-bottom: none; margin-bottom: 0; padding-bottom: 0; }
        .news-link { color: #1d4ed8; text-decoration: none; }
        .news-link:hover { text-decoration: underline; }
        .news-date { font-size: 0.9rem; color: #6b7280; display: block; margin-top: 4px; }
        
        .cal-item { font-size: 1.1rem; padding: 12px 0; border-bottom: 1px solid #e5e7eb; }
        .cal-item:last-child { border-bottom: none; }
        
        .chatbot-fab { position: fixed; bottom: 30px; right: 30px; width: 65px; height: 65px; background-color: #111827; color: white; border-radius: 50%; display: flex; justify-content: center; align-items: center; font-size: 2rem; box-shadow: 0 10px 25px rgba(0,0,0,0.2); cursor: pointer; z-index: 1000; transition: transform 0.2s; user-select: none; }
        .chatbot-fab:hover { transform: scale(1.05); }
        .chatbot-fab:active { transform: scale(0.95); }
        
        .chatbot-window { position: fixed; bottom: 110px; right: 30px; width: 400px; max-width: 90vw; background: #ffffff; border-radius: 16px; box-shadow: 0 15px 35px rgba(0,0,0,0.2); display: none; flex-direction: column; z-index: 999; border: 1px solid #e5e7eb; overflow: hidden; }
        .chatbot-header { background: #111827; color: white; padding: 18px; font-size: 1.2rem; font-weight: bold; display: flex; justify-content: space-between; align-items: center; }
        
        .chat-history { position: relative; height: 450px; max-height: 50vh; overflow-y: auto; padding: 15px; display: flex; flex-direction: column; gap: 12px; background: #f9fafb; scroll-behavior: smooth; }
        .chat-msg { padding: 12px 16px; border-radius: 14px; max-width: 85%; font-size: 1.05rem; line-height: 1.6; word-break: keep-all; box-shadow: 0 1px 2px rgba(0,0,0,0.05); }
        .chat-msg.user { background: #3b82f6; color: white; align-self: flex-end; border-bottom-right-radius: 4px; }
        .chat-msg.ai { background: #ffffff; color: #1f2937; align-self: flex-start; border-bottom-left-radius: 4px; border: 1px solid #e5e7eb; }
        
        .chat-input-area { display: flex; padding: 15px; background: white; border-top: 1px solid #e5e7eb; gap: 10px; }
        .chat-input-area input { flex: 1; padding: 12px; border: 1px solid #d1d5db; border-radius: 8px; font-size: 1rem; outline: none; }
        .chat-input-area button { padding: 12px 18px; background: #3b82f6; color: white; border: none; border-radius: 8px; font-weight: bold; cursor: pointer; transition: background 0.1s; }
        .chat-input-area button:hover { background: #2563eb; }

        /* 챗봇 창 확대 상태 스타일 */
        .chatbot-window.expanded { width: 90vw !important; max-width: 1200px !important; height: 85vh !important; bottom: 7.5vh !important; right: 5vw !important; transition: all 0.3s ease; }
        .chatbot-window.expanded .chat-history { height: calc(85vh - 130px) !important; max-height: none !important; }

        @media (max-width: 768px) {
            .grid { grid-template-columns: repeat(2, 1fr); gap: 10px; }
            .card { padding: 12px; } .card-value { font-size: 1.5rem; }
            .chatbot-window { right: 5vw; width: 90vw; bottom: 90px; }
            .chatbot-fab { bottom: 20px; right: 20px; width: 55px; height: 55px; font-size: 1.5rem; }
            .refresh-btn { position: relative; width: 100%; justify-content: center; margin-top: 10px; }
            .header-wrapper { flex-direction: column; align-items: stretch; margin-bottom: 20px; }
        }
    </style>
    
    <script>
      if ('serviceWorker' in navigator) {
        window.addEventListener('load', () => {
          navigator.serviceWorker.register('sw.js');
        });
      }
    </script>
    
</head>
<body>
<!-- 잠금화면 -->
<div id="lock-screen" style="position: fixed; top: 0; left: 0; width: 100%; height: 100%; background-color: #f3f4f6; z-index: 9999; display: flex; flex-direction: column; justify-content: center; align-items: center;">
    <div style="background: white; padding: 40px; border-radius: 15px; box-shadow: 0 10px 25px rgba(0,0,0,0.1); text-align: center;">
        <h2 style="margin-top: 0; margin-bottom: 20px; color: #111827; font-weight: 800;">🔒 대시보드 잠금</h2>
        <input type="password" id="pw-input" placeholder="비밀번호를 입력하세요" style="width: 100%; box-sizing: border-box; padding: 12px; font-size: 1.1rem; border: 1.5px solid #d1d5db; border-radius: 8px; margin-bottom: 15px; outline: none; text-align: center;">
        <button onclick="checkPassword()" style="width: 100%; padding: 12px; font-size: 1.1rem; background-color: #3b82f6; color: white; border: none; border-radius: 8px; cursor: pointer; font-weight: bold;">입장하기</button>
        <p id="pw-error" style="color: #ef4444; margin-top: 15px; font-weight: 600; display: none;">비밀번호가 틀렸습니다.</p>
    </div>
</div>

<div class="chatbot-fab" onclick="toggleChatbot()">💬</div>

<div class="chatbot-window" id="chatbot-window">
    <div class="chatbot-header">
        <span>🤖 AI 차트 추세 & 증시 분석</span>
        <div>
            <span onclick="clearChat()" style="cursor: pointer; margin-right: 15px; font-size: 1.2rem;" title="대화 초기화">🗑️</span>
            <span id="chat-resize-btn" onclick="toggleChatSize()" style="cursor: pointer; margin-right: 15px; font-size: 1.2rem;" title="크게/작게">🗖</span>
            <span class="chatbot-close" onclick="toggleChatbot()" style="cursor: pointer;" title="닫기">✖</span>
        </div>
    </div>
    <div id="chat-history" class="chat-history">
        <div class="chat-msg ai">
            안녕하세요! 경제 시황과 차트 추세(기술적 흐름)를 객관적으로 분석하는 AI 챗봇입니다.<br><br>
            오늘의 증시 방향성, 각 지수의 상승/하락 차트 추세 판단, 스크랩된 15개 최신 기사 본문 요약에 대해 자유롭게 질문해주세요.<br>
            <span style="font-size: 0.9em; color: #6b7280;">(최초 1회 브라우저에 API 키 설정이 필요합니다.)</span>
        </div>
    </div>
    <div class="chat-input-area">
        <input type="text" id="chat-input" placeholder="질문을 입력하세요...">
        <button onclick="sendChatMessage()">전송</button>
    </div>
</div>

<script>
    function checkPassword() {
        const input = document.getElementById('pw-input').value;
        const _hash = [0x1e, 0x18, 0x1a, 0x19], _k = 0x2a; 
        let isAuth = (input.length === _hash.length);
        if (isAuth) {
            for (let i = 0; i < _hash.length; i++) {
                if ((input.charCodeAt(i) ^ _k) !== _hash[i]) { isAuth = false; break; }
            }
        }
        if (isAuth) {
            document.getElementById('lock-screen').style.display = 'none';
            sessionStorage.setItem('isUnlocked', 'true');
        } else document.getElementById('pw-error').style.display = 'block';
    }
    
    window.onload = function() {
        if (sessionStorage.getItem('isUnlocked') === 'true') document.getElementById('lock-screen').style.display = 'none';
        document.getElementById('pw-input').addEventListener('keydown', function (e) { 
            if (e.key === 'Enter' && !e.isComposing) checkPassword(); 
        });
    }
    
    function toggleChatbot() {
        const win = document.getElementById('chatbot-window');
        if (win.style.display === 'none' || win.style.display === '') {
            win.style.display = 'flex';
            document.getElementById('chat-input').focus();
        } else {
            win.style.display = 'none';
        }
    }

    function toggleChatSize() {
        const win = document.getElementById('chatbot-window');
        const btn = document.getElementById('chat-resize-btn');
        win.classList.toggle('expanded');
        
        if (win.classList.contains('expanded')) {
            btn.innerText = '🗗'; 
            btn.title = '원래 크기로';
        } else {
            btn.innerText = '🗖'; 
            btn.title = '크게 보기';
        }
    }

    function clearChat() {
        if (confirm("대화 내용을 모두 지우고 초기화하시겠습니까?")) {
            chatHistory = [];
            const historyEl = document.getElementById('chat-history');
            historyEl.innerHTML = `
                <div class="chat-msg ai">
                    안녕하세요! 경제 시황과 차트 추세(기술적 흐름)를 객관적으로 분석하는 AI 챗봇입니다.<br><br>
                    오늘의 증시 방향성, 각 지수의 상승/하락 차트 추세 판단, 스크랩된 15개 최신 기사 본문 요약에 대해 자유롭게 질문해주세요.<br>
                    <span style="font-size: 0.9em; color: #6b7280;">(최초 1회 브라우저에 API 키 설정이 필요합니다.)</span>
                </div>
            `;
        }
    }
    
    function toggleAiSection() {
        const content = document.getElementById('ai-section-content');
        const icon = document.getElementById('ai-toggle-icon');
        if (content.style.display === 'none') {
            content.style.display = 'block';
            icon.innerText = '▼';
        } else {
            content.style.display = 'none';
            icon.innerText = '▶';
        }
    }
</script>

{% macro render_metric(label, data_obj, is_int=False, suffix='') %}
    {% set has_ticker = data_obj is mapping and data_obj.get('ticker') %}
    {% if has_ticker %}<a href="https://kr.tradingview.com/chart/?symbol={{ data_obj.ticker }}" target="_blank" class="card-link">{% endif %}
    <div class="card">
        <div class="card-label">{{ label }} {% if data_obj is mapping and data_obj.get('near_52w_high') %}<span title="52주 신고가 근접">🔥</span>{% endif %}</div>
        {% if data_obj is mapping and data_obj.get('value') != "N/A" %}
            <div class="card-value">{% if is_int %}{{ "{:,}".format(data_obj.value|int) }}{% else %}{{ "{:,.2f}".format(data_obj.value) }}{% endif %}{{ suffix }}
            {% if data_obj.get('rating') %} <span style="font-size:1rem; color:#6b7280;">({{ data_obj.rating }})</span>{% endif %}
            </div>
            
            {% if data_obj.get('usd_value') %}
            <div style="font-size: 1rem; color: #4b5563; font-weight: 700; margin-bottom: 5px;">
                ${{ "{:,.2f}".format(data_obj.usd_value) }} / {{ data_obj.get('unit', 'oz') }}
            </div>
            {% endif %}
            
            {% set diff_val = data_obj.diff|abs %}
            {% set diff_fmt = "{:,}".format(diff_val|int) if is_int else "{:,.2f}".format(diff_val) %}
            {% if data_obj.diff > 0 %} <div class="card-delta up">▲ {{ diff_fmt }} ({{ "{:,.2f}".format(data_obj.pct|abs) }}%)</div>
            {% elif data_obj.diff < 0 %} <div class="card-delta down">▼ {{ diff_fmt }} ({{ "{:,.2f}".format(data_obj.pct|abs) }}%)</div>
            {% else %} <div class="card-delta flat">- {{ diff_fmt }} (0.00%)</div> {% endif %}
            
            {% if data_obj.get('trend') and data_obj.get('trend') != "알 수 없음" %}
            {% set trend_color = '#dc2626' if data_obj.trend == '상승추세' else ('#2563eb' if data_obj.trend == '하락추세' else '#475569') %}
            <div><span class="trend-badge" style="color: {{ trend_color }};">{{ data_obj.trend }}</span></div>
            {% endif %}
            
            {% if data_obj.get('sparkline') %}
            <div style="margin-top: 25px; margin-bottom: 10px; width: 100%; height: 45px; position: relative;">
                <svg viewBox="0 0 100 100" preserveAspectRatio="none" style="width: 100%; height: 100%; overflow: visible;">
                    <defs>
                        <linearGradient id="grad_{{ data_obj.safe_id }}" x1="0%" y1="0%" x2="100%" y2="0%">
                            {% if data_obj.diff > 0 %}
                                <stop offset="0%" stop-color="#fca5a5" />
                                <stop offset="100%" stop-color="#dc2626" />
                            {% elif data_obj.diff < 0 %}
                                <stop offset="0%" stop-color="#93c5fd" />
                                <stop offset="100%" stop-color="#2563eb" />
                            {% else %}
                                <stop offset="0%" stop-color="#d1d5db" />
                                <stop offset="100%" stop-color="#6b7280" />
                            {% endif %}
                        </linearGradient>
                    </defs>
                    <polyline fill="none" stroke="url(#grad_{{ data_obj.safe_id }})" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" vector-effect="non-scaling-stroke" points="{{ data_obj.sparkline }}"></polyline>
                </svg>
                
                <div style="position: absolute; left: {{ data_obj.min_x }}%; top: {{ data_obj.min_y }}%; transform: translate(-50%, -50%); pointer-events: none; z-index: 5;">
                    <div style="width: 6px; height: 6px; background: #2563eb; border-radius: 50%; box-shadow: 0 0 0 2px #ffffff; margin: 0 auto;"></div>
                    <div style="position: absolute; top: 12px; left: 50%; transform: translateX(-50%); font-size: 0.75rem; color: #2563eb; font-weight: 800; white-space: nowrap; background: rgba(255, 255, 255, 0.85); padding: 2px 5px; border-radius: 4px; line-height: 1;">
                        최저 {% if is_int %}{{ "{:,}".format(data_obj.min_val|int) }}{% else %}{{ "{:,.2f}".format(data_obj.min_val) }}{% endif %}
                    </div>
                </div>

                <div style="position: absolute; left: {{ data_obj.max_x }}%; top: {{ data_obj.max_y }}%; transform: translate(-50%, -50%); pointer-events: none; z-index: 5;">
                    <div style="width: 6px; height: 6px; background: #dc2626; border-radius: 50%; box-shadow: 0 0 0 2px #ffffff; margin: 0 auto;"></div>
                    <div style="position: absolute; bottom: 12px; left: 50%; transform: translateX(-50%); font-size: 0.75rem; color: #dc2626; font-weight: 800; white-space: nowrap; background: rgba(255, 255, 255, 0.85); padding: 2px 5px; border-radius: 4px; line-height: 1;">
                        최고 {% if is_int %}{{ "{:,}".format(data_obj.max_val|int) }}{% else %}{{ "{:,.2f}".format(data_obj.max_val) }}{% endif %}
                    </div>
                </div>
            </div>
            {% endif %}

            {% if data_obj.get('updated_kst') %}
            <div style="font-size: 0.78rem; color: #6b7280; margin-top: 8px;">🕒 {{ data_obj.updated_kst }} 반영</div>
            {% endif %}
            
        {% else %}
            <div class="card-value" style="font-size: 1.5rem; color:#9ca3af;">조회 불가</div>
        {% endif %}
    </div>
    {% if has_ticker %}</a>{% endif %}
{% endmacro %}

<div class="container">
    <div class="header-wrapper">
        <div class="header-title">📊 실시간 미국 증시 대시보드</div>
        <button class="refresh-btn" onclick="location.href = location.pathname + '?t=' + Date.now();">🔄 새로고침</button>
    </div>

    <div class="tradingview-widget-container" style="margin-bottom: 30px; border-radius: 12px; overflow: hidden; box-shadow: 0 4px 6px -1px rgba(0,0,0,0.1);">
      <div class="tradingview-widget-container__widget"></div>
      <script type="text/javascript" src="https://s3.tradingview.com/external-embedding/tv-widget-ticker-tape.js" async>
      {
      "symbols": [
        { "proName": "FOREXCOM:SPXUSD", "title": "S&P 500" },
        { "proName": "FOREXCOM:NSXUSD", "title": "나스닥 100" },
        { "proName": "NASDAQ:NVDA", "title": "엔비디아" },
        { "proName": "NASDAQ:AAPL", "title": "애플" },
        { "proName": "NASDAQ:MSFT", "title": "마이크로소프트" },
        { "proName": "NASDAQ:TSLA", "title": "테슬라" },
        { "proName": "KRX:005930", "title": "삼성전자" }
      ],
      "showSymbolLogo": true,
      "isTransparent": false,
      "displayMode": "adaptive",
      "colorTheme": "light",
      "locale": "kr"
    }
      </script>
    </div>
    
    <div class="section-title ai-toggle-title" onclick="toggleAiSection()">
        <span>✨ 🤖 AI 오늘의 증시 브리핑</span>
        <span id="ai-toggle-icon" style="font-size: 1.2rem; padding-right: 10px;">▼</span>
    </div>
    
    <div class="list-box" id="ai-section-content" style="margin-bottom: 40px;">
        <p id="ai-summary-text" style="white-space: pre-wrap; font-size: 1.2rem; font-weight: 500; line-height: 1.8;">{{ data.ai_summary }}</p>
    </div>

    <div class="section-title" style="margin-top:0;">📅 이번 주 경제 지표</div>
    <div class="list-box" style="margin-bottom: 30px;">
        {% for event in data.calendar %}
        <div class="cal-item">{{ event.title }}</div>
        {% endfor %}
    </div>

    <div class="section-title" style="margin-top:0;">📰 최신 경제 뉴스 (15개)</div>
    <div class="list-box news-container" style="margin-bottom: 40px;">
        {% for item in data.news %}
        <div class="news-item" data-content="{{ item.content }}">
            <a href="{{ item.link }}" target="_blank" class="news-link">{{ item.title }}</a>
            <span class="news-date">({{ item.date }})</span>
        </div>
        {% endfor %}
    </div>

    <div class="section-title">📈 1. 주요 지수</div>
    <div class="grid">
        {{ render_metric('S&P 500', data.indices['S&P 500']) }}
        {{ render_metric('다우존스', data.indices['다우존스']) }}
        {{ render_metric('나스닥 100', data.indices['나스닥 100']) }}
        {{ render_metric('반도체', data.indices['필라델피아 반도체']) }}
        {{ render_metric('나스닥 생명공학', data.indices['나스닥 생명공학']) }}
        <!-- ASIA_START -->
        {{ render_metric('니케이 225', data.indices['니케이 225']) }}
        {{ render_metric('대만 가권', data.indices['대만 가권']) }}
        <!-- ASIA_END -->
        <!-- EWY_START -->
        {{ render_metric('코스피 야간(EWY)', data.indices['코스피 야간선물']) }}
        <!-- EWY_END -->
    </div>
    
    <div class="section-title">🌐 2. 매크로 및 시장 심리</div>
    <div class="grid">
        {{ render_metric('달러 인덱스', data.macros['달러 인덱스']) }}{{ render_metric('원/달러', data.macros['원/달러 환율'], False, '원') }}{{ render_metric('미국채 10년', data.macros['미국채 10년물'], False, '%') }}{{ render_metric('빅스(VIX)', data.macros['빅스(VIX)']) }}
        {{ render_metric('CNN 공포지수', data.cnn, True) }}
    </div>

    <div class="section-title">💧 3. 연준(FED) 유동성 지표</div>
    <div class="grid">
        {% if data.fed %}
            {{ render_metric('순유동성(Net)', data.fed['Net Liquidity'], True, 'M$') }}
            {{ render_metric('역레포(RRP)', data.fed['Reverse Repo'], True, 'M$') }}
            {{ render_metric('TGA 잔액', data.fed['TGA'], True, 'M$') }}
            {{ render_metric('총 자산', data.fed['Total Assets'], True, 'M$') }}
        {% else %}
            <div class="card"><div class="card-label">연준 유동성</div><div class="card-value" style="font-size: 1.5rem; color:#9ca3af;">조회 불가</div></div>
        {% endif %}
    </div>

    <div class="section-title">🛢️ 4. 원자재 및 귀금속</div>
    <div class="grid">
        {{ render_metric('WTI유', data.commodities['WTI유'], False, '$') }}
        {{ render_metric('브렌트유', data.commodities['브렌트유'], False, '$') }}
        {{ render_metric('금(1돈)', data.gold, True, '원') }}
        {{ render_metric('은(1돈)', data.silver, True, '원') }}
        <!-- COPPER_START -->
        {{ render_metric('구리(파운드)', data.copper, True, '원') }}
        <!-- COPPER_END -->
    </div>

    <div class="section-title">💻 5. 빅테크 & 소프트웨어</div>
    <div class="grid">{% for name, obj in data.tech_soft.items() %}{{ render_metric(name, obj, False, '$') }}{% endfor %}</div>
    <div class="section-title">🧠 6. 반도체 & AI 하드웨어</div>
    <div class="grid">{% for name, obj in data.semi_ai.items() %}{{ render_metric(name, obj, False, '$') }}{% endfor %}</div>
    <div class="section-title">⚡ 7. 에너지 & 인프라</div>
    <div class="grid">{% for name, obj in data.energy_infra.items() %}{{ render_metric(name, obj, False, '$') }}{% endfor %}</div>
    <div class="section-title">🏥 8. 제약 & 헬스케어</div>
    <div class="grid">{% for name, obj in data.health.items() %}{{ render_metric(name, obj, False, '$') }}{% endfor %}</div>
    <div class="section-title">🚀 9. 우주항공 & 모빌리티</div>
    <div class="grid">{% for name, obj in data.space_mobility.items() %}{{ render_metric(name, obj, False, '$') }}{% endfor %}</div>
    <div class="section-title">🏦 10. 금융 & 투자</div>
    <div class="grid">{% for name, obj in data.finance.items() %}{{ render_metric(name, obj, False, '$') }}{% endfor %}</div>
    <div class="section-title">🛍️ 11. 소비재 & 리테일</div>
    <div class="grid">{% for name, obj in data.consumer.items() %}{{ render_metric(name, obj, False, '$') }}{% endfor %}</div>
</div>

<script>
    let chatHistory = [];
    
    async function sendChatMessage() {
        const inputEl = document.getElementById('chat-input');
        const message = inputEl.value.trim();
        
        if (!message) {
            alert("💬 질문을 먼저 입력해주세요!");
            inputEl.focus();
            return;
        }

        let apiKey = localStorage.getItem('gemini_api_key');
        if (!apiKey) {
            apiKey = prompt("AI 채팅을 사용하려면 Gemini API 키를 입력해주세요.\\n(키는 브라우저에만 안전하게 저장됩니다.)");
            if (!apiKey) return;
            localStorage.setItem('gemini_api_key', apiKey.trim());
        }

        if (chatHistory.length === 0) {
            const summaryText = document.getElementById('ai-summary-text').innerText;
            
            const newsNodes = document.querySelectorAll('.news-item');
            const newsList = Array.from(newsNodes).map((node, index) => {
                const title = node.querySelector('.news-link').innerText.replace(/\\n/g, ' ');
                const content = node.getAttribute('data-content') || "본문 요약 정보 없음";
                return `[뉴스 ${index + 1}] 제목: ${title}\\n핵심내용(기사 원문): ${content}`;
            }).join('\\n\\n');
            
            const calNodes = document.querySelectorAll('.cal-item');
            const calList = Array.from(calNodes).map(node => node.innerText).join('\\n- ');
            
            let marketDataInfos = "";
            document.querySelectorAll('.card').forEach(card => {
                const label = card.querySelector('.card-label')?.innerText.replace('🔥', '').trim();
                const value = card.querySelector('.card-value')?.innerText.replace(/\\n/g, ' ').trim();
                const delta = card.querySelector('.card-delta')?.innerText.replace(/\\n/g, ' ').trim() || "-";
                const trend = card.querySelector('.trend-badge')?.innerText.trim() || "추세 데이터 없음";
                
                if(label && value && !value.includes("조회 불가")) {
                    marketDataInfos += `- ${label}: 현재가 ${value} | 등락: ${delta} | 기술적 추세: ${trend}\\n`;
                }
            });

            const today = new Date();
            const todayDateStr = `${today.getFullYear()}년 ${today.getMonth() + 1}월 ${today.getDate()}일`;
            
            const initialPrompt = `당신은 최고 수준의 객관성을 갖춘 거시경제 및 리스크 분석 AI입니다.
현재 기준 날짜는 [${todayDateStr}]입니다. 대화 시 반드시 이 날짜를 '오늘'로 인지하고 답변하세요.

아래 제공된 데이터를 바탕으로 사용자의 질문에 심도 있게 답하세요.

[★할루시네이션(정보 왜곡) 절대 차단 규칙★]
1. 답변 시 스스로 정보를 지어내지 말고, 반드시 아래 제공된 팩트 데이터와 당신(AI)이 가지고 있는 최신정보들을 기반으로 사실 관계를 확인하고 근거하세요.
2. 사용자가 지수 방향성, 원자재(구리, 금, 유가 등), 환율, 특정 종목군을 물어볼 때, 제공된 '현재가 및 추세' 데이터를 적극 활용하여 기술적 흐름을 반영한 분석을 제공하세요.
3. 뉴스를 물어보면 제목만 보지 말고 '핵심내용(기사 원문)'을 정독한 후 구체적인 수치와 이유를 들어 답변하세요.
4. 마크다운 기호를 쓰지 말고 번호(1., 2. 등)를 매겨서 깔끔하게 답변하세요.

[현재 시장 기준 데이터]
- 오늘의 증시 요약: \\n${summaryText}\\n
- 각 지수/종목/원자재 실시간 가격 및 차트 추세: \\n${marketDataInfos}\\n
- 최신 경제 뉴스 (기사 본문 요약 15개): \\n${newsList}\\n
- 주요 경제 지표: \\n- ${calList}\\n

위 내용을 모두 숙지했다면 즉시 분석 답변을 시작할 준비가 되었다고 짧게 응답하세요.`;
            
            chatHistory.push({ "role": "user", "parts": [{ "text": initialPrompt }] });
            chatHistory.push({ "role": "model", "parts": [{ "text": "네, 제공된 데이터와 기사 본문 요약, 그리고 실시간 차트 추세(기술적 흐름) 정보까지 모두 숙지했습니다. 팩트 기반의 심층 분석을 제공해 드릴 준비가 되었습니다. 무엇이 궁금하신가요?" }] });
        }

        appendMessage('user', message);
        inputEl.value = '';
        chatHistory.push({ "role": "user", "parts": [{ "text": message }] });
        
        const loadingId = 'msg-' + Date.now();
        appendMessage('ai', '실시간 차트 추세와 기사 원문을 바탕으로 분석 중...', loadingId);

        try {
            let response = await fetch(`https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent?key=${apiKey}`, {
                method: 'POST', 
                headers: { 'Content-Type': 'application/json' }, 
                body: JSON.stringify({ contents: chatHistory })
            });
            
            let data = await response.json();
            
            if (!response.ok) {
                response = await fetch(`https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent?key=${apiKey}`, {
                    method: 'POST', 
                    headers: { 'Content-Type': 'application/json' }, 
                    body: JSON.stringify({ contents: chatHistory })
                });
                data = await response.json();
                if (!response.ok) throw new Error(data.error?.message || '알 수 없는 API 오류가 발생했습니다.');
            }

            const replyText = data.candidates[0].content.parts[0].text;
            chatHistory.push({ "role": "model", "parts": [{ "text": replyText }] });
            updateMessage(loadingId, replyText);
            
        } catch (error) {
            console.error("API 통신 에러:", error);
            chatHistory.pop(); 
            updateMessage(loadingId, `🚨 오류 발생: ${error.message}<br>잠시 서버 트래픽 지연이 발생했습니다. 새로고침 후 다시 시도해주세요.`);
        }
    }
    
    function appendMessage(role, text, id = null) {
        const historyEl = document.getElementById('chat-history');
        const msgDiv = document.createElement('div');
        msgDiv.className = 'chat-msg ' + role;
        if (id) msgDiv.id = id;
        msgDiv.innerHTML = text.replace(/\\n/g, '<br>');
        historyEl.appendChild(msgDiv); 
        
        historyEl.scrollTop = historyEl.scrollHeight;
    }
    
    function updateMessage(id, text) {
        const historyEl = document.getElementById('chat-history');
        const msgDiv = document.getElementById(id);
        
        if (msgDiv) {
            msgDiv.innerHTML = text.replace(/\\n/g, '<br>');
            historyEl.scrollTo({
                top: msgDiv.offsetTop - 15,
                behavior: 'smooth'
            });
        }
    }
    
    document.getElementById('chat-input').addEventListener('keydown', e => { 
        if (e.key === 'Enter' && !e.isComposing) {
            e.preventDefault();
            sendChatMessage(); 
        }
    });
</script>
</body>
</html>
"""


def generate_html():
    with app.app_context():
        dashboard_data = get_dashboard_data()
        rendered = render_template_string(HTML_TEMPLATE, data=dashboard_data)
        with open("index.html", "w", encoding="utf-8") as f:
            f.write(rendered)


def update_asia_only(html_path="index.html"):
    if not os.path.exists(html_path):
        print("index.html 파일이 없어 전체 생성을 실행합니다.")
        generate_html()
        return

    with open(html_path, "r", encoding="utf-8") as f:
        html = f.read()

    if "<!-- ASIA_START -->" not in html or "<!-- ASIA_END -->" not in html:
        print("ASIA 마커를 찾지 못해 전체 생성을 실행합니다.")
        generate_html()
        return

    macro_match = re.search(
        r"(\{% macro render_metric.*?\{% endmacro %\})",
        HTML_TEMPLATE,
        flags=re.DOTALL
    )
    if not macro_match:
        print("render_metric 매크로를 찾지 못해 전체 생성을 실행합니다.")
        generate_html()
        return

    asia_data = fetch_yfinance_data(
        {'니케이 225': '^N225', '대만 가권': '^TWII'},
        use_intraday=True
    )
    ewy_data = fetch_yfinance_data(
        {'코스피 야간선물': 'EWY'},
        use_intraday=True
    )
    copper_data = get_copper_krw_price(use_intraday=True)

    asia_ok = not (
        asia_data['니케이 225'].get('value') == "N/A"
        and asia_data['대만 가권'].get('value') == "N/A"
    )
    ewy_ok = ewy_data['코스피 야간선물'].get('value') != "N/A"
    copper_ok = copper_data.get('value') != "N/A"

    if not asia_ok and not ewy_ok and not copper_ok:
        print("[경고] 아시아 지수, EWY 및 구리 조회에 실패하여 기존 index.html을 유지합니다.")
        return

    updated_html = html

    if asia_ok:
        asia_template = macro_match.group(1) + """
        <!-- ASIA_START -->
        {{ render_metric('니케이 225', asia_data['니케이 225']) }}
        {{ render_metric('대만 가권', asia_data['대만 가권']) }}
        <!-- ASIA_END -->"""

        with app.app_context():
            new_asia_block = render_template_string(asia_template, asia_data=asia_data).strip()

        updated_html = re.sub(
            r"<!-- ASIA_START -->.*?<!-- ASIA_END -->",
            lambda _: new_asia_block,
            updated_html,
            count=1,
            flags=re.DOTALL
        )

    if ewy_ok:
        ewy_template = macro_match.group(1) + """
        <!-- EWY_START -->
        {{ render_metric('코스피 야간(EWY)', ewy_data['코스피 야간선물']) }}
        <!-- EWY_END -->"""

        with app.app_context():
            new_ewy_block = render_template_string(ewy_template, ewy_data=ewy_data).strip()

        if "<!-- EWY_START -->" in updated_html and "<!-- EWY_END -->" in updated_html:
            updated_html = re.sub(
                r"<!-- EWY_START -->.*?<!-- EWY_END -->",
                lambda _: new_ewy_block,
                updated_html,
                count=1,
                flags=re.DOTALL
            )
        else:
            updated_html = re.sub(
                r'<a href="https://kr\.tradingview\.com/chart/\?symbol=EWY"[^>]*>.*?</a>',
                lambda _: new_ewy_block,
                updated_html,
                count=1,
                flags=re.DOTALL
            )

    if copper_ok:
        copper_template = macro_match.group(1) + """
        <!-- COPPER_START -->
        {{ render_metric('구리(파운드)', copper_data, True, '원') }}
        <!-- COPPER_END -->"""

        with app.app_context():
            new_copper_block = render_template_string(copper_template, copper_data=copper_data).strip()

        if "<!-- COPPER_START -->" in updated_html and "<!-- COPPER_END -->" in updated_html:
            updated_html = re.sub(
                r"<!-- COPPER_START -->.*?<!-- COPPER_END -->",
                lambda _: new_copper_block,
                updated_html,
                count=1,
                flags=re.DOTALL
            )
        else:
            updated_html = re.sub(
                r'<a href="https://kr\.tradingview\.com/chart/\?symbol=HG1!"[^>]*>.*?</a>',
                lambda _: new_copper_block,
                updated_html,
                count=1,
                flags=re.DOTALL
            )

    with open(html_path, "w", encoding="utf-8") as f:
        f.write(updated_html)

    print(
        f"[실시간 업데이트 완료] "
        f"니케이 225: {asia_data['니케이 225'].get('value')} ({asia_data['니케이 225'].get('diff'):+.2f}, {asia_data['니케이 225'].get('updated_kst')}) | "
        f"대만 가권: {asia_data['대만 가권'].get('value')} ({asia_data['대만 가권'].get('diff'):+.2f}, {asia_data['대만 가권'].get('updated_kst')}) | "
        f"코스피 야간(EWY): {ewy_data['코스피 야간선물'].get('value')} ({ewy_data['코스피 야간선물'].get('diff'):+.2f}, {ewy_data['코스피 야간선물'].get('updated_kst')}) | "
        f"구리(파운드): {copper_data.get('value')}원 (${float(copper_data.get('usd_value') or 0):.2f}/lb, {int(copper_data.get('diff', 0)):+d}원, {copper_data.get('updated_kst')})"
    )


if __name__ == "__main__":
    if "--asia" in sys.argv:
        update_asia_only()
    else:
        generate_html()
