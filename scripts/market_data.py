"""Fail-closed, decimal-preserving market validation. Never promotes legacy data."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext, ROUND_HALF_UP
from pathlib import Path
from functools import lru_cache
from urllib.parse import unquote, urlparse
from zoneinfo import ZoneInfo
import os
import re
import tempfile
import math

import requests
import simplejson as json
from bs4 import BeautifulSoup
import yfinance as yf
import exchange_calendars as calendars
import pandas as pd
from local_gold import GOLD_ID, refresh_gold
from market_timezones import apply_region_timezones
from trading_sessions import annotate_sessions
from free_sources import fetch_shenzhen, fetch_tsm, fetch_nasdaq_cap
from samsung_cap import fetch_share_counts, freshest_company_cap, cap_unavailable
from exchange_caps import retain_primary_cap

FIELDS = ('indexValue', 'marketCap', 'changePercent', 'absoluteChange',
          'previousClose', 'dayHigh', 'dayLow', 'volume', 'marketCapUSD')
EXCHANGES = {'NMS': 'NASDAQ', 'NGM': 'NASDAQ', 'NCM': 'NASDAQ', 'NYQ': 'NYSE',
             'ASE': 'NYSEAMERICAN', 'NSE': 'NSE', 'NSI': 'NSE', 'BSE': 'BOM', 'HKG': 'HKG',
             'KSC': 'KRX', 'SHH': 'SHA', 'SHZ': 'SHE'}
EXCHANGES.update({value:value for value in list(EXCHANGES.values())})
INDEX_IDS = {'^BSESN': 'SENSEX:INDEXBOM', '^IXIC': '.IXIC:INDEXNASDAQ',
             '^HSI': 'HSI:INDEXHANGSENG', '000001.SS': '000001:SHA',
             '399001.SZ': '399001:SHE'}
# Google beta index headers omit currency: these are index points, not FX.
# Only these exact canonical instruments may supply a missing denomination.
INDEX_CURRENCIES = {'SENSEX:INDEXBOM': 'INR', '.IXIC:INDEXNASDAQ': 'USD',
                    'HSI:INDEXHANGSENG': 'HKD', '000001:SHA': 'CNY',
                    '399001:SHE': 'CNY'}
PAIRS = {'INR=X': ('USD', 'INR'), 'JPY=X': ('USD', 'JPY'),
         'CNY=X': ('USD', 'CNY'), 'EURUSD=X': ('EUR', 'USD'),
         'GBPUSD=X': ('GBP', 'USD'), 'HKD=X': ('USD', 'HKD'),
         'KRW=X': ('USD', 'KRW')}
# Google continuous series are displayed as indicative observations of these
# commodity benchmarks, never claimed to match Yahoo's expiry/roll selection.
GOOGLE_FUTURES = {'ALI=F':'ALIW00:COMEX', 'HG=F':'HGW00:COMEX',
    'ZC=F':'ZCW00:CBOT', 'CL=F':'CLW00:NYMEX', 'GC=F':'GCW00:COMEX',
    'NG=F':'NGW00:NYMEX', 'SI=F':'SIW00:COMEX', 'ZS=F':'ZSW00:CBOT',
    'ZW=F':'ZWW00:CBOT'}
# Explicit issuer aliases, never replacements for a different listed instrument.
ALIASES = {'TSM': ['taiwan semiconductor', 'taiwan semicndctr mnufctrng'],
           'GE': ['general electric company'], 'TCS.NS': ['tata consultancy'],
           'SPCX': ['space exploration technologies'], 'ETERNAL.NS': ['eternal'],
           'KIMS.NS': ['krishna institute'], 'AMD': ['advanced micro devices'],
           'DIVISLAB.NS': ['divi s laboratories', 'divis laboratories'],
           'ADANIPORTS.NS': ['adani ports and special economic zone',
                             'adani ports special economic zone']}
CALENDARS = {'NMS': 'XNYS', 'NGM': 'XNYS', 'NCM': 'XNYS', 'NYQ': 'XNYS',
             'NIM': 'XNYS', 'HKG': 'XHKG', 'KSC': 'XKRX', 'SHH': 'XSHG'}


@lru_cache(maxsize=12)
def exchange_calendar(name):
    return calendars.get_calendar(name)


def session_state(quote, now):
    state = {'REGULAR': 'OPEN', 'PRE': 'PRE_MARKET', 'POST': 'AFTER_HOURS',
             'PREPRE': 'CLOSED', 'POSTPOST': 'CLOSED', 'CLOSED': 'CLOSED'}.get(quote.get('marketState'))
    if not state:
        raise ValueError('MARKET_STATUS_UNAVAILABLE')
    local_day = now.astimezone(ZoneInfo(quote['exchangeTimezoneName'])).date()
    name = CALENDARS.get(quote.get('exchange'))
    if name:
        cal = exchange_calendar(name)
        day, minute = pd.Timestamp(local_day), pd.Timestamp(now).floor('min')
        if not cal.is_session(day):
            if state == 'OPEN':
                raise ValueError('MARKET_STATUS_CALENDAR_CONFLICT')
            return ('WEEKEND' if local_day.weekday() >= 5 else 'HOLIDAY'), name
        if cal.is_break_minute(minute):
            return 'BREAK', name
        if cal.is_open_on_minute(minute) and state == 'CLOSED':
            raise ValueError('MARKET_STATUS_CALENDAR_CONFLICT')
        if not cal.is_open_on_minute(minute) and state == 'OPEN':
            raise ValueError('MARKET_STATUS_CALENDAR_CONFLICT')
    if local_day.weekday() >= 5 and state == 'CLOSED':
        state = 'WEEKEND'
    return state, name


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def decimal(value):
    if value is None or isinstance(value, bool) or value == '':
        raise ValueError('MISSING_NUMBER')
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError('INVALID_NUMBER') from exc
    if not result.is_finite():
        raise ValueError('NONFINITE_NUMBER')
    return result


def timestamp(value):
    if isinstance(value, (int, Decimal)):
        return datetime.fromtimestamp(int(value), timezone.utc)
    result = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    if result.tzinfo is None:
        raise ValueError('NAIVE_TIMESTAMP')
    return result.astimezone(timezone.utc)


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'), use_decimal=True)


def atomic_write(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    def finite(value):
        if isinstance(value, Decimal) and not value.is_finite() or isinstance(value, float) and not math.isfinite(value):
            raise ValueError('NONFINITE_NUMBER')
        if isinstance(value, dict):
            for child in value.values(): finite(child)
        elif isinstance(value, list):
            for child in value: finite(child)
    finite(payload)
    body = json.dumps(payload, use_decimal=True, allow_nan=False, indent=2, ensure_ascii=False) + '\n'
    if path.exists() and path.read_text(encoding='utf-8') == body:
        return False
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix='.' + path.name, suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as out:
            out.write(body)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
    return True


def yahoo_quotes(symbols):
    """One batch, raw JSON Decimal parsing; bounded request, no fast_info mixing."""
    result = {}
    yf.set_tz_cache_location(os.getenv('YF_CACHE_DIR', 'work/yf-cache'))
    for offset in range(0, len(symbols), 50):
        batch = symbols[offset:offset + 50]
        # yfinance owns Yahoo cookie/crumb negotiation. Pin its adapter version.
        response = yf.Ticker(batch[0])._data.get(
            'https://query1.finance.yahoo.com/v7/finance/quote',
            params={'symbols': ','.join(batch)}, timeout=12)
        response.raise_for_status()
        payload = json.loads(response.text, use_decimal=True)
        for quote in payload.get('quoteResponse', {}).get('result', []):
            if quote.get('symbol') in batch:
                quote['_retrieved_at'] = now_iso()
                result[quote['symbol']] = quote
    return result


def google_id(symbol, quote):
    if symbol in PAIRS:
        return '-'.join(PAIRS[symbol])
    if symbol in INDEX_IDS:
        return INDEX_IDS[symbol]
    # Continuous futures do not prove identical expiry/roll methodology.
    if quote.get('quoteType') != 'EQUITY':
        raise ValueError('INDEPENDENT_INSTRUMENT_MAPPING_UNAVAILABLE')
    exchange = EXCHANGES.get(quote.get('exchange'))
    if not exchange:
        raise ValueError('UNSUPPORTED_EXCHANGE')
    code = symbol.split('.')[0]
    if exchange == 'HKG':
        code = code.zfill(4)
    return code + ':' + exchange


def display_number(text):
    match = re.search(r'[-+]?\d[\d,]*(?:\.\d+)?', text)
    if not match:
        raise ValueError('MISSING_NUMBER')
    return decimal(match.group().replace(',', ''))


def parse_google(body, identifier):
    soup = BeautifulSoup(body, 'html.parser')
    canonical = soup.select_one('link[rel="canonical"]')
    if not canonical or unquote(urlparse(canonical.get('href', '')).path).split('/')[-1] != identifier:
        raise ValueError('GOOGLE_IDENTITY_MISMATCH')
    nodes = soup.select('[data-last-price][data-last-normal-market-timestamp]')
    if not nodes:
        return parse_google_beta(soup, identifier)
    if len(nodes) != 1:
        raise ValueError('GOOGLE_QUOTE_SCHEMA_CHANGED')
    node = nodes[0]
    result = {'source': 'Google Finance', 'id': identifier,
              'currency': node.get('data-currency-code'), 'exchange': node.get('data-exchange'),
              'price': decimal(node['data-last-price']),
              'timestamp': timestamp(int(node['data-last-normal-market-timestamp'])).isoformat(),
              'retrieved_at': now_iso(), 'session': 'REGULAR'}
    heading = soup.select_one('.zzDege')
    result['name'] = heading.get_text(' ', strip=True) if heading else ''
    if identifier in {'-'.join(pair) for pair in PAIRS.values()}:
        # The canonical currency-pair URL itself specifies the denominator currency.
        result['currency'] = identifier.split('-')[1]
        result['exchange'] = 'CCY'
    shown = node.select_one('.YMlKec')
    if shown:
        displayed = display_number(shown.get_text())
        # Google embeds float artifacts for futures; use its displayed precision
        # only when the raw value rounds to that exact displayed observation.
        if result['price'].quantize(Decimal(1).scaleb(displayed.as_tuple().exponent), rounding=ROUND_HALF_UP) == displayed:
            result['price'] = displayed
    for row in soup.select('.gyFHrc'):
        label, value = row.select_one('.mfs7Fc'), row.select_one('.P6K39c')
        if not label or not value:
            continue
        key, raw = label.get_text(strip=True), value.get_text(' ', strip=True)
        try:
            if key == 'Previous close':
                result['previousClose'] = display_number(raw)
            elif key == 'Day range':
                nums = re.findall(r'\d[\d,]*(?:\.\d+)?', raw)
                if len(nums) == 2:
                    result['dayLow'], result['dayHigh'] = [decimal(n.replace(',', '')) for n in nums]
            elif key == 'Market cap':
                match = re.fullmatch(r'([\d.,]+)\s*([TBMK]?)\s+([A-Z]{3})', raw)
                if match and match[3] == result['currency']:
                    base = decimal(match[1].replace(',', ''))
                    scale = Decimal(10) ** {'T': 12, 'B': 9, 'M': 6, 'K': 3, '': 0}[match[2]]
                    result['marketCap'] = base * scale
                    result['cap_resolution'] = Decimal(10) ** base.as_tuple().exponent * scale
        except ValueError:
            continue
    return result


def parse_google_beta(soup, identifier):
    """Read the beta page's JSON quote, never execute its JavaScript.

    Match the instrument inside the payload as well as the canonical URL.
    Slot 17 is the regular-session time; slots 11/18 are not substitutes.
    Market cap uses the displayed precision, not an embedded float artifact.
    """
    matches = []
    def visit(value):
        if not isinstance(value, list):
            return
        if len(value) > 21 and value[21] == identifier:
            if isinstance(value[5], list) and len(value[5]) >= 4:
                matches.append(value)
                return
        for child in value:
            visit(child)
    # ds:2 is the main quote header. Other datasets contain watchlists,
    # comparisons and separately cached copies with different timestamps.
    for script in soup.select('script'):
        raw = script.string or ''
        if not raw.startswith('AF_initDataCallback(') or not re.search(r"key:\s*'ds:2'", raw):
            continue
        match = re.search(r'\bdata\s*:', raw)
        if match:
            try:
                payload, _ = json.JSONDecoder(parse_float=Decimal).raw_decode(raw[match.end():].lstrip())
                visit(payload)
            except (ValueError, TypeError):
                continue
    if not matches:
        raise ValueError('GOOGLE_QUOTE_SCHEMA_CHANGED')
    quote = matches[0]
    if any(q[:19] != quote[:19] for q in matches):
        raise ValueError('GOOGLE_CONFLICTING_QUOTE_SNAPSHOTS')
    fx = identifier in {'-'.join(pair) for pair in PAIRS.values()}
    if fx:
        if not isinstance(quote[15], list) or quote[15][:2] != identifier.split('-'):
            raise ValueError('GOOGLE_IDENTITY_MISMATCH')
        currency, exchange = identifier.split('-')[1], 'CCY'
    else:
        if quote[1] != identifier.split(':'):
            raise ValueError('GOOGLE_IDENTITY_MISMATCH')
        currency, exchange = quote[4], quote[1][1]
        if currency is None and identifier in INDEX_CURRENCIES:
            currency = INDEX_CURRENCIES[identifier]
    if not isinstance(quote[17], list) or not quote[17] or not isinstance(quote[17][0], int):
        raise ValueError('GOOGLE_QUOTE_TIMESTAMP_UNAVAILABLE')
    precision = quote[5][3]
    if not isinstance(precision, int) or not 0 <= precision <= 12:
        raise ValueError('GOOGLE_QUOTE_SCHEMA_CHANGED')
    price = decimal(quote[5][0]).quantize(Decimal(1).scaleb(-precision), rounding=ROUND_HALF_UP)
    result = {'source': 'Google Finance', 'id': identifier, 'name': quote[2],
              'currency': currency, 'exchange': exchange, 'price': price,
              'timestamp': timestamp(quote[17][0]).isoformat(),
              'retrieved_at': now_iso(), 'session': 'REGULAR'}
    # The regular quote header's daily percentage belongs to this observation.
    # Extended-hours percentages live in other slots and must not replace it.
    if len(quote[5]) > 2 and quote[5][2] is not None:
        result['reportedChangePercent'] = decimal(quote[5][2])
    if quote[7] is not None:
        result['previousClose'] = decimal(quote[7])
    # These are the primary quote's Overview stats, repeated for desktop/mobile.
    stats = {}
    for row in soup.select('.KxsRFb'):
        label, value = row.select_one('.SwQK7'), row.select_one('.dO6ijd')
        if label and value:
            key, raw = label.get_text(strip=True), value.get_text(' ', strip=True)
            if key in stats and stats[key] != raw:
                raise ValueError('GOOGLE_CONFLICTING_QUOTE_SNAPSHOTS')
            stats[key] = raw
    for label, field in [('High', 'dayHigh'), ('Low', 'dayLow')]:
        if label in stats and re.search(r'\d', stats[label]):
            result[field] = display_number(stats[label])
    cap = re.fullmatch(r'([\d.,]+)\s*([TBMK]?)', stats.get('Mkt. cap', ''))
    if cap:
        base = decimal(cap[1].replace(',', ''))
        scale = Decimal(10) ** {'T': 12, 'B': 9, 'M': 6, 'K': 3, '': 0}[cap[2]]
        result.update(marketCap=base * scale,
                      cap_resolution=Decimal(10) ** base.as_tuple().exponent * scale)
    return result


def fetch_google(identifier):
    # Google serves both legacy and beta pages during its rollout. Retry a
    # failed identity/schema check on the direct beta route, without weakening
    # canonical URL, payload identity or currency-direction validation.
    equity = identifier.rsplit(':', 1)[-1] in {'NASDAQ','NYSE','NYSEAMERICAN','NSE','BOM','HKG','KRX'}
    headers = {'Cache-Control': 'no-cache'}
    if not equity:
        headers['User-Agent'] = 'Mozilla/5.0'
    best, error, conflict_time = None, None, None
    for route in ('quote/', 'beta/quote/'):
        try:
            response = requests.get('https://www.google.com/finance/' + route + identifier,
                                    headers=headers,
                                    params={'hl': 'en'}, timeout=(4, 10))
            response.raise_for_status()
            quote = parse_google(response.text, identifier)
            if (identifier in GOOGLE_FUTURES.values() and best is not None
                    and timestamp(quote['timestamp']) == timestamp(best['timestamp'])
                    and (quote.get('price') != best.get('price')
                         or quote.get('currency') != best.get('currency')
                         or (quote.get('reportedChangePercent') is not None
                             and best.get('reportedChangePercent') is not None
                             and decimal(quote['reportedChangePercent']).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                                 != decimal(best['reportedChangePercent']).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)))):
                conflict_time = timestamp(quote['timestamp'])
            if best is None or timestamp(quote['timestamp']) > timestamp(best['timestamp']):
                best = quote
            # Retry old FX and NSE observations too; never replace a valid newer quote
            # with an older response or turn its retrieval time into quote time.
            fx = identifier in {'-'.join(pair) for pair in PAIRS.values()}
            retry_age = 480 if fx else 1800 if identifier.endswith(':NSE') else None
            future = identifier in GOOGLE_FUTURES.values()
            if not equity and not fx and not future and identifier not in INDEX_CURRENCIES and (retry_age is None or (datetime.now(timezone.utc)-timestamp(best['timestamp'])).total_seconds() <= retry_age):
                return best
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            error = exc
    if best is not None and conflict_time == timestamp(best['timestamp']):
        raise ValueError('GOOGLE_FUTURES_SNAPSHOT_CONFLICT')
    if best is not None:
        return best
    raise error


def issuer_matches(name, candidate, symbol):
    def normalize(s):
        s = re.sub(r'[^a-z0-9]+', ' ', s.lower()).strip()
        return re.sub(r'\b(ltd|limited|inc|corporation|corp)\b', '', s).strip()
    candidate = normalize(candidate)
    options = [normalize(name.split('(')[0])] + ALIASES.get(symbol, [])
    return any(option and (option in candidate or candidate and candidate in option) for option in options)


def validate_pair(row, symbol, a, b, now):
    if a.get('symbol') != symbol:
        raise ValueError('TICKER_MISMATCH')
    expected_type = 'CURRENCY' if symbol in PAIRS else 'INDEX' if symbol in INDEX_IDS else 'FUTURE' if symbol.endswith('=F') else 'EQUITY'
    if a.get('quoteType') != expected_type:
        raise ValueError('SECURITY_TYPE_MISMATCH')
    if expected_type == 'EQUITY':
        if not issuer_matches(row['name'], a.get('longName') or a.get('shortName', ''), symbol) or not issuer_matches(row['name'], b['name'], symbol):
            raise ValueError('ISSUER_IDENTITY_REQUIRES_REVIEW')
        if EXCHANGES.get(a.get('exchange')) != b.get('exchange'):
            raise ValueError('EXCHANGE_MISMATCH')
    if expected_type == 'CURRENCY' and a.get('currency') != PAIRS[symbol][1]:
        raise ValueError('FX_DIRECTION_MISMATCH')
    if expected_type == 'INDEX':
        # An index level has units of points, not a monetary conversion.
        if b.get('exchange') != INDEX_IDS[symbol].split(':')[1]:
            raise ValueError('INDEX_EXCHANGE_MISMATCH')
    elif not a.get('currency') or a['currency'] != b.get('currency'):
        raise ValueError('CURRENCY_MISMATCH')
    if b.get('id') != google_id(symbol, a):
        raise ValueError('INDEPENDENT_INSTRUMENT_ID_MISMATCH')
    ZoneInfo(a['exchangeTimezoneName'])
    state, _ = session_state(a, now)
    ta, tb = timestamp(a['regularMarketTime']), timestamp(b['timestamp'])
    if min((now-ta).total_seconds(), (now-tb).total_seconds()) < -120:
        raise ValueError('FUTURE_TIMESTAMP')
    policy = quote_policy(symbol, state)
    if abs((ta-tb).total_seconds()) > policy['max_timestamp_skew_seconds']:
        raise ValueError('INCOMPARABLE_SOURCE_TIMESTAMPS')
    # Closing quotes can span long weekends; never label them live.
    max_age = policy['max_quote_age_seconds']
    if max((now-ta).total_seconds(), (now-tb).total_seconds()) > max_age:
        raise ValueError('STALE_SOURCE_DATA')
    price, other = decimal(a['regularMarketPrice']), decimal(b['price'])
    if price <= 0 or other <= 0:
        raise ValueError('NONPOSITIVE_PRICE')
    if abs(price-other) / other > policy['price_relative_tolerance']:
        raise ValueError('SOURCE_CONFLICT')
    if symbol in PAIRS:
        # Neither public adapter documents bid/ask/midpoint. Never infer it.
        basis = a.get('quote_basis')
        if basis not in {'bid', 'ask', 'midpoint', 'last'} or basis != b.get('quote_basis'):
            raise ValueError('FX_QUOTE_BASIS_UNCONFIRMED')
    # Split-shaped jumps are NOT automatically exempted.
    if row.get('verification_version') == 1 and row.get('indexValue'):
        if abs(price / decimal(row['indexValue']) - 1) > Decimal('0.35'):
            # Two independent comparable quotes must agree tightly before accepting.
            if abs(price-other) / other > Decimal('0.0005'):
                raise ValueError('OUTLIER_REQUIRES_ADDITIONAL_VALIDATION')
    return ta, tb


def quote_policy(symbol, state):
    """Conservative acceptance limits, not a guarantee of provider accuracy."""
    fx = symbol in PAIRS
    return {'policy_version': 2,
            'price_relative_tolerance': Decimal('0.0001') if fx else Decimal('0.001') if symbol in INDEX_IDS else Decimal('0.005'),
            'max_timestamp_skew_seconds': 60 if fx else 1200,
            # FX: disclosed three-minute Google delay plus one refresh interval.
            'max_quote_age_seconds': 480 if fx else 1800 if state == 'OPEN' else 7200 if state == 'BREAK' else 7 * 86400}


def google_fx(row, symbol, quote, now, source='Google Finance'):
    """Display a directly sourced FX observation without claiming corroboration."""
    if symbol not in PAIRS or quote.get('id') != '-'.join(PAIRS[symbol]):
        raise ValueError('FX_DIRECTION_MISMATCH')
    if quote.get('currency') != PAIRS[symbol][1]:
        raise ValueError('CURRENCY_MISMATCH')
    price = decimal(quote['price'])
    if price <= 0:
        raise ValueError('NONPOSITIVE_PRICE')
    ts = timestamp(quote['timestamp'])
    age = (now-ts).total_seconds()
    if age < -120:
        raise ValueError('FUTURE_TIMESTAMP')
    status = 'STALE' if age > 480 else 'INDICATIVE'
    out = deepcopy(row)
    for key in ['error', 'validation_evidence', 'field_conflicts', 'outlier_validation', 'reference_fallback']:
        out.pop(key, None)
    for field in FIELDS:
        out[field] = None
    out.update(verification_version=1, validation_status=status, validationStatus=status,
        quote_quality='INDICATIVE', validation_scope=source + ' observation; not independently verified',
        source=source, source_timestamp=quote['timestamp'], retrieved_at=quote['retrieved_at'],
        source_symbol=symbol, currency=PAIRS[symbol][1], base_currency=PAIRS[symbol][0],
        quote_currency=PAIRS[symbol][1], instrument_type='CURRENCY', exchange='CCY',
        quote_basis='unspecified', market_status='UNKNOWN', market_timezone='UTC',
        market_status_basis='Source quote does not establish current market session',
        quote_policy={'policy_version':3, 'max_quote_age_seconds':480}, indexValue=price,
        field_metadata={field: {'validation_status':'DATA_UNAVAILABLE'} for field in FIELDS})
    out['field_metadata']['indexValue'] = {'validation_status':status, 'source':source,
        'source_timestamp':quote['timestamp'], 'retrieved_at':quote['retrieved_at'],
        'decimal':format(price,'f'), 'currency':PAIRS[symbol][1], 'verification_sources':[]}
    out.update(sourceTimestamp=out['source_timestamp'], retrievedAt=out['retrieved_at'],
               marketStatus=out['market_status'], marketTimezone=out['market_timezone'])
    out = fill_google_fields(out, quote, now, source=source)
    if source == 'Google Finance' and quote.get('reportedChangePercent') is not None:
        # Google's header uses the unrounded rate, which may round differently
        # from a percentage recomputed with the displayed rate.
        reported = decimal(quote['reportedChangePercent'])
        out['changePercent'] = reported
        out['field_metadata']['changePercent'] = {
            **out['field_metadata']['indexValue'], 'decimal': format(reported, 'f'),
            'currency': None, 'basis': 'Google Finance reported daily change',
        }
    return out


def freshest_fx(row, symbol, google, yahoo, now):
    """Prefer fresh Google FX; disclose Yahoo fallback without mixing closes."""
    candidates, errors = [], []
    fallback_reason = 'Google Finance unavailable or older than 8 minutes'
    try:
        if 'error' in google:
            raise ValueError(google['error'])
        candidate = google_fx(row, symbol, google, now)
        candidate['reference_policy'] = 'GOOGLE_FINANCE_FX_V1'
        candidates.append(candidate)
        previous_time = (timestamp(row['source_timestamp'])
                         if row.get('verification_version') == 1 and row.get('source_timestamp') else None)
        older_than_saved = previous_time is not None and timestamp(candidate['source_timestamp']) < previous_time
        if candidate['validation_status'] != 'STALE' and not older_than_saved:
            return candidate
        if older_than_saved:
            fallback_reason = 'Google Finance quote predates the saved observation'
    except (ValueError, KeyError, TypeError) as exc:
        errors.append(str(exc))
    try:
        if yahoo.get('symbol') != symbol or yahoo.get('quoteType') != 'CURRENCY':
            raise ValueError('FX_IDENTITY_MISMATCH')
        if yahoo.get('currency') != PAIRS[symbol][1]:
            raise ValueError('FX_DIRECTION_MISMATCH')
        quote = {'id': '-'.join(PAIRS[symbol]), 'currency': yahoo['currency'],
                 'price': yahoo['regularMarketPrice'],
                 'timestamp': timestamp(yahoo['regularMarketTime']).isoformat(),
                 'retrieved_at': yahoo['_retrieved_at']}
        if yahoo.get('regularMarketPreviousClose') is not None:
            quote['previousClose'] = yahoo['regularMarketPreviousClose']
        candidate = google_fx(row, symbol, quote, now, source='Yahoo Finance')
        candidate.update(reference_policy='GOOGLE_FINANCE_FX_V1',
                         reference_fallback=fallback_reason + '; Yahoo Finance observation')
        candidates.append(candidate)
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        errors.append(str(exc))
    if not candidates:
        raise ValueError(errors[0] or 'FX_SOURCE_UNAVAILABLE')
    return max(candidates, key=lambda item: timestamp(item['source_timestamp']))


def fill_google_fields(out, quote, now, source='Google Finance'):
    """Fill missing/stale fields from the same Google snapshot, explicitly labelled."""
    age = (now-timestamp(quote['timestamp'])).total_seconds()
    if age < -120:
        raise ValueError('FUTURE_TIMESTAMP')
    status = 'STALE' if age > out.get('quote_policy', {}).get('max_quote_age_seconds', 1800) else 'INDICATIVE'
    values = {f:quote[f] for f in ['marketCap','previousClose','dayHigh','dayLow'] if quote.get(f) is not None}
    prev = decimal(quote['previousClose']) if quote.get('previousClose') is not None else None
    if prev is not None and prev > 0:
        with localcontext() as ctx:
            ctx.prec = 34
            values['absoluteChange'] = decimal(quote['price']) - prev
            values['changePercent'] = (values['absoluteChange']/prev*100).quantize(Decimal('0.000001'), rounding=ROUND_HALF_UP)
    for field, value in values.items():
        old = out['field_metadata'].get(field, {})
        if out.get(field) is not None and old.get('validation_status') not in {'STALE','DATA_UNAVAILABLE'}:
            continue
        value = decimal(value)
        if field not in {'absoluteChange','changePercent'} and value <= 0:
            continue
        out[field] = value
        meta = {'validation_status':status, 'quality':'INDICATIVE', 'source':source,
            'source_timestamp':quote['timestamp'], 'retrieved_at':quote['retrieved_at'],
            'decimal':format(value,'f'), 'currency':quote.get('currency'), 'verification_sources':[]}
        if field in {'absoluteChange','changePercent'}:
            meta.update(calculation=source + ' quote minus same-source previous close' if field == 'absoluteChange' else '(' + source + ' quote / same-source previous close - 1) * 100; rounded to 6 decimal places',
                        input_price=quote['price'], input_previous_close=prev)
        if field == 'marketCap':
            meta.update(display_resolution=quote.get('cap_resolution'), timestamp_scope='quote snapshot; provider market cap, not independently verified')
        out['field_metadata'][field] = meta
    if out.get('currency') == 'USD' and out.get('marketCap') is not None:
        out['marketCapUSD'] = out['marketCap']
        out['field_metadata']['marketCapUSD'] = deepcopy(out['field_metadata']['marketCap'])
    return out


def google_observation(row, symbol, quote, identity, now):
    future = symbol in GOOGLE_FUTURES
    expected = GOOGLE_FUTURES[symbol] if future else google_id(symbol, identity)
    if quote.get('id') != expected or quote.get('exchange') != expected.split(':')[1]:
        raise ValueError('INDEPENDENT_INSTRUMENT_ID_MISMATCH')
    if symbol not in INDEX_IDS and not issuer_matches(row['name'], quote.get('name',''), symbol):
        # Google calls the soybean series singular.
        if not (symbol == 'ZS=F' and quote.get('name') == 'Soybean Continuous Contract'):
            raise ValueError('ISSUER_IDENTITY_REQUIRES_REVIEW')
    # The canonical W00 instrument ID and exchange identify Google's continuous
    # series. Beta pages shorten the heading to e.g. "Crude Oil"; that heading
    # is not an expiry identifier. Keep the exact instrument and issuer checks.
    expected_currency = identity.get('quote_currency') or identity.get('currency') or row.get('quote_currency') or row.get('currency')
    if not quote.get('currency') or expected_currency and quote['currency'] != expected_currency:
        raise ValueError('CURRENCY_MISMATCH')
    price = decimal(quote['price'])
    if price <= 0:
        raise ValueError('NONPOSITIVE_PRICE')
    age = (now-timestamp(quote['timestamp'])).total_seconds()
    if age < -120:
        raise ValueError('FUTURE_TIMESTAMP')
    out = deepcopy(row)
    for key in ['error','validation_evidence','field_conflicts','outlier_validation']:
        out.pop(key, None)
    out.update({f:None for f in FIELDS})
    state, calendar, zone = 'UNKNOWN', None, 'UTC'
    if not future and identity.get('symbol') == symbol:
        try:
            if (-120 <= (now-timestamp(identity['_retrieved_at'])).total_seconds() <= 300
                    and EXCHANGES.get(identity.get('exchange')) == quote['exchange']):
                state, calendar = session_state(identity, now)
                zone = identity['exchangeTimezoneName']
        except (ValueError, KeyError, TypeError):
            pass
    policy = quote_policy(symbol, state)
    # Without a current identified session, retain the conservative 30-minute limit.
    if state == 'UNKNOWN':
        policy['max_quote_age_seconds'] = 1800
    status = 'STALE' if age > policy['max_quote_age_seconds'] else 'INDICATIVE'
    out.update(indexValue=price, verification_version=1, validation_status=status, validationStatus=status,
        quote_quality='INDICATIVE', source='Google Finance', source_timestamp=quote['timestamp'],
        retrieved_at=quote['retrieved_at'], source_symbol=symbol, google_instrument=expected,
        currency=quote['currency'], quote_currency=quote['currency'], exchange=quote['exchange'],
        instrument_type='FUTURE' if future else 'INDEX' if symbol in INDEX_IDS else 'EQUITY',
        market_status=state, market_timezone=zone, calendar=calendar, quote_policy=policy,
        market_status_basis='Fresh same-symbol Yahoo session metadata' if state != 'UNKNOWN' else 'Current session unavailable',
        validation_scope='Google continuous series; expiry/roll equivalence to Yahoo not established' if future else 'Google observation; not independently verified',
        field_metadata={f:{'validation_status':'DATA_UNAVAILABLE'} for f in FIELDS})
    out['field_metadata']['indexValue'] = {'validation_status':status,'quality':'INDICATIVE',
        'source':'Google Finance','source_timestamp':quote['timestamp'],'retrieved_at':quote['retrieved_at'],
        'decimal':format(price,'f'),'currency':quote['currency'],'verification_sources':[]}
    out.update(sourceTimestamp=out['source_timestamp'],retrievedAt=out['retrieved_at'],marketStatus=out['market_status'],marketTimezone=out['market_timezone'])
    out = fill_google_fields(out, quote, now)
    if future and quote.get('reportedChangePercent') is not None:
        value = decimal(quote['reportedChangePercent'])
        out['changePercent'] = value
        out['field_metadata']['changePercent'] = {
            **out['field_metadata']['indexValue'], 'decimal':format(value, 'f'),
            'currency':None, 'basis':'Google Finance reported futures daily change',
        }
    return out


def soybean_dated_reference(row, yahoo, now):
    """A separate dated quote; never replace the continuous soybean series."""
    if (row.get('ticker') != 'ZS=F' or row.get('google_instrument') != 'ZSW00:CBOT'
            or yahoo.get('symbol') != 'ZS=F' or yahoo.get('quoteType') != 'FUTURE'
            or yahoo.get('exchange') != 'CBT' or yahoo.get('currency') != 'USX'):
        return None
    name = re.fullmatch(r'Soybean Futures,\s*(Jan|Mar|May|Jul|Aug|Sep|Nov)-(20\d{2})',
                        yahoo.get('shortName') or '')
    if not name:
        return None
    try:
        ts = timestamp(yahoo['regularMarketTime'])
        retrieved = timestamp(yahoo['_retrieved_at'])
        price = decimal(yahoo['regularMarketPrice'])
        if (price <= 0 or not -120 <= (now-ts).total_seconds() <= 1800
                or not -120 <= (now-retrieved).total_seconds() <= 300
                or ts <= timestamp(row['source_timestamp'])):
            return None
    except (ValueError, KeyError, TypeError, OverflowError):
        return None
    return dict(contract=name[1] + ' ' + name[2], decimal=format(price, 'f'),
                source='Yahoo Finance', source_timestamp=ts.isoformat(),
                retrieved_at=retrieved.isoformat(), max_quote_age_seconds=1800)


def unavailable(row, reason):
    result = deepcopy(row)
    symbol = row.get('source_symbol') or row.get('ticker')
    result['quote_policy'] = quote_policy(symbol, row.get('market_status'))
    if row.get('verification_version') == 1 and row.get('source_timestamp') and (row.get('field_metadata', {}).get('indexValue', {}).get('validation_status') in {'VERIFIED', 'STALE'} or row.get('quote_quality') == 'INDICATIVE' and row.get('indexValue') is not None):
        result['validation_status'] = 'STALE'
        for meta in result.get('field_metadata', {}).values():
            if meta.get('validation_status') in {'VERIFIED', 'INDICATIVE'}:
                meta.update(validation_status='STALE', reason=reason)
    else:
        # Preserve historical bytes as evidence, never reuse as verified history.
        result.setdefault('legacy_snapshot', {k: row[k] for k in FIELDS if k in row})
        for field in FIELDS:
            result[field] = None
        result['validation_status'] = 'DATA_UNAVAILABLE'
        result['source_timestamp'] = None
        result['market_status'] = 'TEMPORARILY_UNAVAILABLE'
    result['validationStatus'] = result['validation_status']
    result['error'] = {'status': 'VALIDATION_FAILED', 'reason': reason}
    return result


def prevent_quote_regression(previous, candidate):
    """Never replace a saved observation with an older provider response.

    Preserve the whole snapshot (including native/converted cap provenance),
    and mark it stale because this attempt did not confirm that observation.
    A ticker migration is a different instrument and must not retain old data.
    """
    if (previous.get('verification_version') != 1
            or previous.get('ticker') != candidate.get('ticker')
            or not previous.get('source_timestamp')
            or not candidate.get('source_timestamp')):
        return candidate
    if timestamp(candidate['source_timestamp']) >= timestamp(previous['source_timestamp']):
        return candidate
    retained = unavailable(previous, 'OLDER_SOURCE_OBSERVATION')
    retained['rejected_observation'] = {
        'source': candidate.get('source'),
        'source_timestamp': candidate['source_timestamp'],
        'retrieved_at': candidate.get('retrieved_at'),
    }
    return retained


def yahoo_observation(row, symbol, quote, now):
    """Explicit single-source fallback for equities/indexes, never futures."""
    expected = 'INDEX' if symbol in INDEX_IDS else 'EQUITY'
    if symbol in PAIRS or symbol in GOOGLE_FUTURES or quote.get('symbol') != symbol or quote.get('quoteType') != expected:
        raise ValueError('SECURITY_IDENTITY_MISMATCH')
    if expected == 'EQUITY' and not issuer_matches(row['name'], quote.get('longName') or quote.get('shortName', ''), symbol):
        raise ValueError('ISSUER_IDENTITY_REQUIRES_REVIEW')
    expected_currency = row.get('quote_currency') or row.get('currency')
    if not quote.get('currency') or expected_currency and quote['currency'] != expected_currency:
        raise ValueError('CURRENCY_MISMATCH')
    if row.get('exchange') and EXCHANGES.get(row['exchange'], row['exchange']) != EXCHANGES.get(quote.get('exchange'), quote.get('exchange')):
        raise ValueError('EXCHANGE_MISMATCH')
    state, calendar = session_state(quote, now)
    ts = timestamp(quote['regularMarketTime'])
    age = (now-ts).total_seconds()
    if age < -120 or decimal(quote['regularMarketPrice']) <= 0:
        raise ValueError('INVALID_SOURCE_QUOTE')
    policy = quote_policy(symbol, state)
    status = 'STALE' if age > policy['max_quote_age_seconds'] else 'INDICATIVE'
    out = deepcopy(row)
    for key in ['error', 'validation_evidence', 'field_conflicts', 'google_instrument']:
        out.pop(key, None)
    out.update({field: None for field in FIELDS})
    price = decimal(quote['regularMarketPrice'])
    out.update(indexValue=price, verification_version=1, validation_status=status, validationStatus=status,
        quote_quality='INDICATIVE', source='Yahoo Finance', source_timestamp=ts.isoformat(),
        retrieved_at=quote['_retrieved_at'], currency=quote['currency'], quote_currency=quote['currency'],
        source_symbol=symbol, instrument_type=expected, exchange=quote['exchange'],
        market_status=state, market_timezone=quote['exchangeTimezoneName'], calendar=calendar,
        market_status_basis='Yahoo Finance', quote_policy=policy,
        validation_scope='Yahoo Finance observation; not independently verified',
        field_metadata={field: {'validation_status':'DATA_UNAVAILABLE'} for field in FIELDS})
    out['field_metadata']['indexValue'] = dict(validation_status=status, quality='INDICATIVE',
        source='Yahoo Finance', source_timestamp=ts.isoformat(), retrieved_at=quote['_retrieved_at'],
        decimal=format(price, 'f'), currency=quote['currency'], verification_sources=[])
    fields = dict(price=price, timestamp=ts.isoformat(), retrieved_at=quote['_retrieved_at'], currency=quote['currency'])
    for target, key in [('previousClose','regularMarketPreviousClose'), ('marketCap','marketCap'),
                        ('dayHigh','regularMarketDayHigh'), ('dayLow','regularMarketDayLow')]:
        if quote.get(key) is not None:
            fields[target] = quote[key]
    out.update(sourceTimestamp=out['source_timestamp'], retrievedAt=out['retrieved_at'],
               marketStatus=state, marketTimezone=out['market_timezone'])
    return fill_google_fields(out, fields, now, source='Yahoo Finance')


def accepted(row, symbol, a, b, now):
    ta, tb = validate_pair(row, symbol, a, b, now)
    state, calendar_name = session_state(a, now)
    out = deepcopy(row)
    out.pop('quote_quality', None)
    out.pop('error', None)
    out.pop('field_conflicts', None)
    for field in FIELDS:
        out[field] = None
    out.update(verification_version=1, validation_status='VERIFIED', validationStatus='VERIFIED',
               validation_scope='regular-session quote; other fields have independent field_metadata status',
               source='Google Finance', source_timestamp=b['timestamp'],
               retrieved_at=b['retrieved_at'], quote_currency=a['currency'], currency=a['currency'],
               exchange=a['exchange'], market_timezone=a['exchangeTimezoneName'],
               source_symbol=symbol, instrument_type=a['quoteType'], quote_session='REGULAR',
               market_status=state, calendar=calendar_name,
               market_status_basis='Yahoo Finance + exchange_calendars' if calendar_name else 'Yahoo Finance; holiday calendar unavailable',
               provider_market_state=a['marketState'], field_metadata={})
    out['quote_policy'] = quote_policy(symbol, state)
    if now.astimezone(ZoneInfo(a['exchangeTimezoneName'])).weekday() >= 5 and out['market_status'] == 'CLOSED':
        out['market_status'] = 'WEEKEND'
    def put(field, value, source='Google Finance', resolution=None):
        value = decimal(value)
        out[field] = value
        out['field_metadata'][field] = {'validation_status': 'VERIFIED', 'source': source,
            'source_timestamp': b['timestamp'] if source == 'Google Finance' else ta.isoformat(),
            'retrieved_at': b['retrieved_at'] if source == 'Google Finance' else a['_retrieved_at'],
            'decimal': format(value, 'f'), 'currency': a['currency'],
            'verification_sources': ['Google Finance', 'Yahoo Finance']}
        if resolution:
            out['field_metadata'][field]['verification_resolution'] = resolution
        if field == 'marketCap':
            out['field_metadata'][field]['timestamp_scope'] = 'quote snapshot; provider supplies no market-cap-specific timestamp'
    put('indexValue', b['price'])
    for field, key in [('previousClose', 'regularMarketPreviousClose'), ('dayHigh', 'regularMarketDayHigh'), ('dayLow', 'regularMarketDayLow')]:
        if b.get(field) is not None and a.get(key) is not None:
            v, w = decimal(b[field]), decimal(a[key])
            tolerance = Decimal('0.0001') if field == 'previousClose' else Decimal('0.005')
            if v > 0 and abs(v-w)/v <= tolerance:
                put(field, v)
            else:
                out.setdefault('field_conflicts', []).append(field)
    if out['dayLow'] and out['dayHigh'] and out['dayLow'] > out['dayHigh']:
        raise ValueError('INVALID_DAY_RANGE')
    # Keep price, previous close and changes on the same Google observation.
    # Yahoo may corroborate the observation but its later change is not the
    # change belonging to the displayed Google price.
    if out['previousClose']:
        prev, price = decimal(out['previousClose']), decimal(out['indexValue'])
        with localcontext() as context:
            context.prec = 34
            calculated = price - prev
            pct = (calculated / prev * 100).quantize(Decimal('0.000001'), rounding=ROUND_HALF_UP)
        for field, value in [('absoluteChange', calculated), ('changePercent', pct)]:
            put(field, value)
            out['field_metadata'][field].update(
                calculation='Google quote minus same-source previous close' if field == 'absoluteChange' else
                    '(Google quote / same-source previous close - 1) * 100; rounded to 6 decimal places',
                input_price=price, input_previous_close=prev, currency=None if field == 'changePercent' else a['currency'])
    # During pre-market Google can roll its previous-close field forward while
    # its regular price/time still belongs to the previous session. Use Yahoo's
    # regular-session close only when the displayed prices match exactly.
    if ('previousClose' in out.get('field_conflicts', [])
            and a.get('quoteType') == 'EQUITY' and a.get('currency') == 'USD'
            and EXCHANGES.get(a.get('exchange')) in {'NYSE', 'NASDAQ', 'NYSEAMERICAN'}
            and decimal(a['regularMarketPrice']) == decimal(b['price'])
            and ta.astimezone(ZoneInfo('America/New_York')).date()
                == tb.astimezone(ZoneInfo('America/New_York')).date()
            and a.get('regularMarketPreviousClose') is not None
            and decimal(a['regularMarketPreviousClose']) > 0):
        prev, price = decimal(a['regularMarketPreviousClose']), decimal(a['regularMarketPrice'])
        with localcontext() as context:
            context.prec = 34
            change = price - prev
            pct = (change / prev * 100).quantize(Decimal('0.000001'), rounding=ROUND_HALF_UP)
        for field, value in [('previousClose', prev), ('absoluteChange', change), ('changePercent', pct)]:
            put(field, value, 'Yahoo Finance')
            out['field_metadata'][field].update(validation_status='INDICATIVE', quality='INDICATIVE',
                verification_sources=[], input_price=price, input_previous_close=prev,
                currency=None if field == 'changePercent' else a['currency'],
                calculation='Yahoo regular-session price and previous close; price exactly matches displayed Google quote',
                rejected_google_previous_close=b.get('previousClose'))
    if a.get('marketCap') is not None and b.get('marketCap') is not None:
        cap = decimal(a['marketCap'])
        if cap > 0 and abs(cap-b['marketCap']) <= b['cap_resolution']/2:
            put('marketCap', cap, 'Yahoo Finance', b['cap_resolution'])
        else:
            out.setdefault('field_conflicts', []).append('marketCap')
    if symbol in PAIRS:
        out['base_currency'], out['quote_currency'] = PAIRS[symbol]
        out['quote_basis'] = a['quote_basis']
    out['sourceTimestamp'], out['marketStatus'], out['marketTimezone'] = out['source_timestamp'], out['market_status'], out['market_timezone']
    out['retrievedAt'] = out['retrieved_at']
    out['validation_evidence'] = {'google_id': b['id'], 'yahoo_symbol': symbol,
        'google_timestamp': tb.isoformat(), 'yahoo_timestamp': ta.isoformat(),
        'google_price': b['price'], 'yahoo_price': a['regularMarketPrice'],
        **out['quote_policy']}
    out['country'] = {'NMS': 'US', 'NGM': 'US', 'NCM': 'US', 'NYQ': 'US',
        'NSI': 'IN', 'NSE': 'IN', 'BSE': 'IN', 'HKG': 'HK', 'KSC': 'KR',
        'SHH': 'CN', 'SHZ': 'CN', 'NIM': 'US'}.get(a['exchange'])
    out['country_basis'] = 'listing exchange; not issuer domicile'
    if a['quoteType'] == 'INDEX':
        out['value_unit'] = 'index points'
        out['field_metadata']['indexValue']['currency'] = None
    if out['currency'] == 'USD' and out['marketCap'] is not None:
        out['marketCapUSD'] = out['marketCap']
        out['field_metadata']['marketCapUSD'] = deepcopy(out['field_metadata']['marketCap'])
    if row.get('verification_version') == 1 and row.get('indexValue'):
        if abs(decimal(out['indexValue']) / decimal(row['indexValue']) - 1) > Decimal('0.35'):
            out['outlier_validation'] = 'Two comparable independent quotes agree within 0.05%; corporate action not inferred'
    for field in FIELDS:
        if out.get(field) is not None:
            continue
        old_meta = row.get('field_metadata', {}).get(field, {})
        if (row.get('verification_version') == 1 and row.get('quote_currency') == out['quote_currency']
                and row.get('currency') == out['currency'] and row.get(field) is not None
                and old_meta.get('validation_status') in {'VERIFIED', 'STALE'}):
            out[field] = row[field]
            out['field_metadata'][field] = dict(old_meta, validation_status='STALE',
                reason='SOURCE_CONFLICT' if field in out.get('field_conflicts', []) else 'NEW_FIELD_UNCONFIRMED')
        else:
            out['field_metadata'][field] = {'validation_status': 'DATA_UNAVAILABLE',
                'reason': 'SOURCE_CONFLICT' if field in out.get('field_conflicts', []) else 'SOURCE_FIELD_UNCONFIRMED'}
    return out


def convert_usd(row, fx):
    if row.get('validation_status') not in {'VERIFIED','INDICATIVE','STALE'} or row.get('marketCap') is None:
        return row
    if row['quote_currency'] == 'USD':
        for key in ['nativeMarketCap', 'native_market_cap_metadata', 'fxRate', 'fxTimestamp',
                    'fx_metadata', 'last_verified_fx_metadata']:
            row.pop(key, None)
        row['marketCapUSD'] = row['marketCap']
        row['field_metadata']['marketCapUSD'] = deepcopy(row['field_metadata']['marketCap'])
        return row
    # Failed refreshes can return a previous USD-converted snapshot. Never
    # reinterpret those dollars as KRW/HKD and divide them a second time.
    if row.get('currency') == 'USD':
        return row
    if row.get('currency') != row['quote_currency']:
        raise ValueError('CURRENCY_MISMATCH')
    row['nativeMarketCap'] = row['marketCap']
    row['native_market_cap_metadata'] = deepcopy(row['field_metadata']['marketCap'])
    if not fx or fx.get('validation_status') not in {'VERIFIED','INDICATIVE','STALE'}:
        # The native quote is still useful when only the FX feed is down.
        row['marketCapUSD'] = None
        row['fxValidation'] = 'DATA_UNAVAILABLE'
        row['field_metadata']['marketCapUSD'] = {'validation_status': 'DATA_UNAVAILABLE', 'reason': 'FX_UNAVAILABLE'}
        for key in ['fxRate', 'fxTimestamp', 'fx_metadata']:
            row.pop(key, None)
        return row
    if fx.get('base_currency') != 'USD' or fx.get('quote_currency') != row['quote_currency']:
        raise ValueError('FX_DIRECTION_MISMATCH')
    rate = decimal(fx['indexValue'])
    if rate <= 0:
        raise ValueError('NONPOSITIVE_PRICE')
    with localcontext() as context:
        context.prec = 34
        usd = decimal(row['nativeMarketCap']) / rate
    cap_status = row['field_metadata']['marketCap']['validation_status']
    conversion_status = 'STALE' if 'STALE' in {cap_status,fx['validation_status']} else 'VERIFIED' if cap_status == fx['validation_status'] == 'VERIFIED' else 'INDICATIVE'
    row.update(marketCap=usd, marketCapUSD=usd, currency='USD', fxRate=fx['indexValue'],
               fxTimestamp=fx['source_timestamp'], fxValidation=conversion_status)
    row['fx_metadata'] = {'base_currency': 'USD', 'quote_currency': row['quote_currency'],
        'source_timestamp': fx['source_timestamp'], 'source': fx['source'],
        'market_cap_source_timestamp': row['field_metadata']['marketCap']['source_timestamp'],
        'timestamp_skew_seconds': abs((timestamp(row['source_timestamp'])-timestamp(fx['source_timestamp'])).total_seconds()),
        'calculation': 'nativeMarketCap / units_of_native_currency_per_USD', 'decimal_precision': 34}
    row['field_metadata']['marketCap'].update(decimal=format(usd, 'f'), currency='USD', calculation='FX conversion')
    row['field_metadata']['marketCap'].update(validation_status=conversion_status,
        quality='INDICATIVE' if conversion_status != 'VERIFIED' else 'VERIFIED',
        fx_source_timestamp=fx['source_timestamp'], fx_source=fx['source'])
    row['field_metadata']['marketCapUSD'] = deepcopy(row['field_metadata']['marketCap'])
    return row


def apply_free_source(row, symbol, extra, yahoo, now):
    """Use fresher index quotes or corroborate caps, preserving honest provenance."""
    if symbol == '399001.SZ':
        ts = timestamp(extra['timestamp'])
        age = (now-ts).total_seconds()
        if age < -120 or age > 1800:
            raise ValueError('EASTMONEY_QUOTE_NOT_CURRENT')
        if row.get('source_timestamp') and ts <= timestamp(row['source_timestamp']):
            return row
        out = deepcopy(row)
        for key in ['error', 'field_conflicts', 'validation_evidence', 'google_instrument']:
            out.pop(key, None)
        out.update({field: None for field in FIELDS})
        out.update(indexValue=extra['price'], previousClose=extra['previousClose'],
                   absoluteChange=extra['price']-extra['previousClose'], changePercent=extra['changePercent'],
                   verification_version=1, validation_status='INDICATIVE', validationStatus='INDICATIVE',
                   source='Eastmoney', source_timestamp=extra['timestamp'], retrieved_at=extra['retrieved_at'],
                   sourceTimestamp=extra['timestamp'], retrievedAt=extra['retrieved_at'],
                   quote_quality='INDICATIVE', market_status='UNKNOWN', marketStatus='UNKNOWN',
                   market_timezone='Asia/Shanghai', marketTimezone='Asia/Shanghai',
                   market_status_basis='Source provides quote time, not current session state',
                   value_unit='index points', quote_policy={'max_quote_age_seconds':1800},
                   validation_scope='Eastmoney observation; not independently verified',
                   field_metadata={field:{'validation_status':'DATA_UNAVAILABLE'} for field in FIELDS})
        for field in ['indexValue','previousClose','absoluteChange','changePercent']:
            out['field_metadata'][field] = dict(validation_status='INDICATIVE', quality='INDICATIVE',
                source='Eastmoney', source_timestamp=extra['timestamp'], retrieved_at=extra['retrieved_at'],
                decimal=format(out[field], 'f'), currency=None, verification_sources=[])
        return out
    if extra.get('source') == 'Nasdaq':
        name = row.get('name') or ('TSMC' if symbol == 'TSM' else '')
        if (yahoo.get('symbol') != symbol or extra.get('symbol') != symbol
                or yahoo.get('quoteType') != 'EQUITY' or yahoo.get('currency') != 'USD'
                or EXCHANGES.get(yahoo.get('exchange')) != extra.get('exchange')
                or not issuer_matches(name, yahoo.get('longName') or yahoo.get('shortName', ''), symbol)
                or not issuer_matches(name, extra.get('company_name', ''), symbol)):
            raise ValueError('NASDAQ_YAHOO_IDENTITY_MISMATCH')
        ts = timestamp(yahoo['regularMarketTime'])
        state, _ = session_state(yahoo, now)
        if (ts.astimezone(ZoneInfo('America/New_York')).date().isoformat() != extra['source_date']
                or (now-ts).total_seconds() < -120
                or (now-ts).total_seconds() > quote_policy(symbol,state)['max_quote_age_seconds']):
            raise ValueError('NASDAQ_YAHOO_DATE_MISMATCH')
        cap, price = decimal(yahoo['marketCap']), decimal(yahoo['regularMarketPrice'])
        if min(cap, price, decimal(extra['marketCap']), decimal(extra['price'])) <= 0:
            raise ValueError('NONPOSITIVE_PRICE')
        cap_difference = abs(cap-extra['marketCap']) / cap
        implied_shares_difference = abs(cap / price - extra['marketCap'] / extra['price']) / (cap / price)
        if (cap_difference > Decimal('0.001')
                or implied_shares_difference > Decimal('0.0005')
                or abs(price-extra['price']) / price > Decimal('0.001')):
            raise ValueError('NASDAQ_YAHOO_CAP_CONFLICT')
        # Near matches may reflect asynchronous prices. They remain indicative:
        # implied shares are a diagnostic, not official shares outstanding.
        status = 'VERIFIED' if cap_difference <= Decimal('0.0001') else 'INDICATIVE'
        old_meta = row.get('field_metadata', {}).get('marketCap', {})
        old_time = old_meta.get('source_timestamp')
        snapshot_skew = None
        if old_time and ts < timestamp(old_time):
            prior = timestamp(old_time)
            # Google attaches its quote time to a cap with no cap-specific time.
            # A slightly later unverified snapshot must not veto an otherwise
            # corroborated same-session cap. Saved verified/stale caps retain
            # strict ordering; older sessions and large skews remain rejected.
            snapshot_skew = (prior-ts).total_seconds()
            comparable_indicative = (
                old_meta.get('validation_status') == 'INDICATIVE'
                and old_meta.get('source') == 'Google Finance'
                and 'quote snapshot' in old_meta.get('timestamp_scope', '')
                and prior.astimezone(ZoneInfo('America/New_York')).date()
                    == ts.astimezone(ZoneInfo('America/New_York')).date()
                and snapshot_skew <= quote_policy(symbol, state)['max_timestamp_skew_seconds'])
            if not comparable_indicative:
                raise ValueError('OLDER_CAP_OBSERVATION')
        out = deepcopy(row)
        out.update(marketCap=cap, marketCapUSD=cap, currency='USD')
        out['field_metadata']['marketCap'] = dict(validation_status=status, source='Yahoo Finance',
            source_timestamp=ts.isoformat(), retrieved_at=yahoo['_retrieved_at'], decimal=format(cap,'f'),
            currency='USD', verification_sources=['Yahoo Finance','Nasdaq'] if status == 'VERIFIED' else [],
            comparison_sources=['Yahoo Finance','Nasdaq'],
            valuation_basis='Provider-reported USD cap for ' + symbol + '; share-class scope not independently verified',
            timestamp_scope='Yahoo quote time; neither provider gives a market-cap-specific timestamp',
            corroboration={'source':'Nasdaq', 'marketCap':extra['marketCap'],
                'source_date':extra['source_date'], 'retrieved_at':extra['retrieved_at'],
                'relative_tolerance':Decimal('0.0001'), 'relative_difference':cap_difference,
                'indicative_cap_tolerance':Decimal('0.001'),
                'implied_shares_relative_difference':implied_shares_difference,
                'implied_shares_tolerance':Decimal('0.0005'),
                'result':'STRICT_MATCH' if status == 'VERIFIED' else 'NEAR_MATCH_NOT_VERIFIED'})
        out['field_metadata']['marketCapUSD'] = deepcopy(out['field_metadata']['marketCap'])
        if snapshot_skew is not None:
            out['field_metadata']['marketCap']['replaced_indicative_snapshot'] = {
                'source': old_meta['source'], 'source_timestamp': old_time,
                'quote_timestamp_skew_seconds': snapshot_skew,
                'reason': 'CORROBORATED_SAME_SESSION_CAP',
            }
            out['field_metadata']['marketCapUSD'] = deepcopy(out['field_metadata']['marketCap'])
        # Preserve Google's disagreement as evidence, not as a failed Nasdaq check.
        return out
    return row


def needs_nasdaq_cap(symbol, quote, google):
    """Spend two extra requests only on conflicting/missing US-listed caps."""
    if (quote.get('quoteType') != 'EQUITY' or quote.get('currency') != 'USD'
            or EXCHANGES.get(quote.get('exchange')) not in {'NYSE', 'NASDAQ', 'NYSEAMERICAN'}
            or quote.get('symbol') != symbol or not quote.get('marketCap')):
        return False
    if google.get('marketCap') is None:
        return True
    return abs(decimal(quote['marketCap']) - decimal(google['marketCap'])) > decimal(google.get('cap_resolution', 0)) / 2


def nasdaq_snapshot(row, symbol, quote, now):
    """Direct exchange observation when cap providers disagree; stays indicative."""
    if (quote.get('symbol') != symbol or row.get('quote_currency') != 'USD'
            or EXCHANGES.get(row.get('exchange')) != quote.get('exchange')
            or not issuer_matches(row['name'], quote.get('company_name', ''), symbol)):
        raise ValueError('NASDAQ_SNAPSHOT_IDENTITY_MISMATCH')
    ts = timestamp(row['source_timestamp'])
    if (ts.astimezone(ZoneInfo('America/New_York')).date().isoformat() != quote.get('source_date')
            or not -120 <= (now-ts).total_seconds() <= quote_policy(symbol, row.get('market_status'))['max_quote_age_seconds']):
        raise ValueError('NASDAQ_SNAPSHOT_DATE_MISMATCH')
    price, cap = decimal(quote['price']), decimal(quote['marketCap'])
    if min(price,cap) <= 0 or abs(price-decimal(row['indexValue']))/price > Decimal('0.005'):
        raise ValueError('NASDAQ_SNAPSHOT_PRICE_MISMATCH')
    out = deepcopy(row)
    out.update(marketCap=cap, marketCapUSD=cap, currency='USD')
    out.setdefault('field_metadata', {})['marketCap'] = dict(validation_status='INDICATIVE', quality='INDICATIVE',
        source='Nasdaq', decimal=format(cap,'f'), currency='USD', source_timestamp=ts.isoformat(),
        source_date=quote['source_date'], retrieved_at=quote['retrieved_at'], verification_sources=[],
        valuation_basis='Nasdaq-reported company cap for ' + symbol + '; share-class scope not independently verified',
        timestamp_scope='Matched regular-session date; timestamp belongs to the price row; Nasdaq supplies no cap-specific time',
        exchange_price=price, source_check=deepcopy(row.get('field_metadata', {}).get('marketCap', {}).get('source_check', {})),
        reconciliation='Direct exchange cap selected after provider disagreement')
    out['field_metadata']['marketCapUSD'] = deepcopy(out['field_metadata']['marketCap'])
    return out


def indian_google_cap(row, previous, symbol, quote, identity, now):
    """Direct Google Finance cap; no BSE requests, values or reference checks."""
    if not symbol.endswith('.NS') or quote.get('id') != google_id(symbol, identity):
        raise ValueError('INDIA_CAP_IDENTITY_MISMATCH')
    if quote.get('currency') != 'INR' or quote.get('exchange') != 'NSE':
        raise ValueError('INDIA_CAP_LISTING_MISMATCH')
    if not issuer_matches(row['name'], quote.get('name', ''), symbol):
        raise ValueError('INDIA_CAP_ISSUER_MISMATCH')
    if not -120 <= (now-timestamp(quote['retrieved_at'])).total_seconds() <= 300:
        raise ValueError('INDIA_CAP_RETRIEVAL_NOT_CURRENT')
    # Yahoo may establish the current session, but supplies no cap or price here.
    state = 'UNKNOWN'
    if identity.get('symbol') == symbol:
        try:
            if -120 <= (now-timestamp(identity['_retrieved_at'])).total_seconds() <= 300:
                state, _ = session_state(identity, now)
        except (ValueError, KeyError, TypeError):
            pass
    limit = 604800 if state in {'CLOSED', 'WEEKEND', 'HOLIDAY', 'PRE_MARKET', 'AFTER_HOURS'} else 7200 if state == 'BREAK' else 1800
    ts = timestamp(quote['timestamp'])
    if not -120 <= (now-ts).total_seconds() <= limit:
        raise ValueError('INDIA_CAP_QUOTE_STALE')
    price_session = row.get('field_metadata', {}).get('indexValue', {}).get('trading_session', {}).get('date')
    comparison_date = (datetime.fromisoformat(price_session).date() if price_session else
                       timestamp(row['source_timestamp']).astimezone(ZoneInfo('Asia/Kolkata')).date() if row.get('source_timestamp') else None)
    if comparison_date and ts.astimezone(ZoneInfo('Asia/Kolkata')).date() < comparison_date:
        raise ValueError('INDIA_CAP_OLDER_SESSION')
    cap, price = decimal(quote['marketCap']), decimal(quote['price'])
    if min(cap, price) <= 0:
        raise ValueError('INDIA_CAP_NONPOSITIVE_INPUT')
    old = previous.get('field_metadata', {}).get('marketCap', {})
    if old.get('source') == 'Google Finance' and old.get('source_timestamp') and ts < timestamp(old['source_timestamp']):
        raise ValueError('INDIA_CAP_OLDER_OBSERVATION')
    out = deepcopy(row)
    out.update(marketCap=cap, marketCapUSD=None, currency='INR')
    out.setdefault('field_metadata', {})['marketCap'] = dict(validation_status='INDICATIVE', quality='INDICATIVE',
        source='Google Finance', source_timestamp=ts.isoformat(), retrieved_at=quote['retrieved_at'],
        decimal=format(cap, 'f'), currency='INR', verification_sources=[], max_quote_age_seconds=limit,
        valuation_basis='Google Finance reported company cap; indicative, share scope not independently verified',
        timestamp_scope='Google quote snapshot; no separate cap-specific timestamp',
        reference='https://www.google.com/finance/quote/' + quote['id'],
        display_resolution=quote.get('cap_resolution'),
        reconciliation='Direct Google Finance observation; no independent cap verification')
    out['field_metadata']['marketCapUSD'] = {'validation_status':'DATA_UNAVAILABLE', 'reason':'INR_LISTING'}
    return out


def indian_cap_unavailable(row, previous, reason, now):
    """Retain only a prior Google cap; remove unapproved BSE data on failures."""
    old = previous.get('field_metadata', {}).get('marketCap', {})
    if old.get('source') == 'Google Finance' and previous.get('marketCap') is not None:
        out = retain_primary_cap(row, previous, {'Google Finance'}, now, reason, force_stale=True)
        meta = out['field_metadata']['marketCap']
        for key in ['bse_reference', 'implied_share_count_difference', 'source_check']:
            meta.pop(key, None)
        meta.update(valuation_basis='Google Finance reported company cap; indicative, share scope not independently verified',
            reconciliation='Previous Google Finance cap retained; current request failed')
        return out
    out = deepcopy(row)
    out.update(marketCap=None, marketCapUSD=None)
    for field in ['marketCap', 'marketCapUSD']:
        out.setdefault('field_metadata', {})[field] = dict(validation_status='DATA_UNAVAILABLE',
            source='Google Finance', reason=reason)
    return out


def rolled_us_session_change(row, symbol, quote, identity, now):
    """Recover a zeroed pre-market header only from the identical closing quote."""
    try:
        if (quote.get('currency') != 'USD' or quote.get('exchange') not in {'NASDAQ','NYSE','NYSEAMERICAN'}
                or quote.get('reportedChangePercent') is None or decimal(quote['reportedChangePercent']) != 0
                or decimal(quote['previousClose']) != decimal(quote['price'])
                or identity.get('symbol') != symbol or identity.get('quoteType') != 'EQUITY'
                or identity.get('marketState') not in {'PRE','PREPRE'}
                or identity.get('currency') != 'USD'
                or EXCHANGES.get(identity.get('exchange')) != quote['exchange']
                or not issuer_matches(row['name'], identity.get('longName') or identity.get('shortName',''), symbol)
                or not -120 <= (now-timestamp(identity['_retrieved_at'])).total_seconds() <= 300
                or timestamp(identity['regularMarketTime']) != timestamp(quote['timestamp'])
                or decimal(identity['regularMarketPrice']) != decimal(quote['price'])):
            return None
        ts = timestamp(quote['timestamp'])
        if ts.astimezone(ZoneInfo('America/New_York')).date() >= now.astimezone(ZoneInfo('America/New_York')).date():
            return None
        prev = decimal(identity['regularMarketPreviousClose'])
        price = decimal(identity['regularMarketPrice'])
        if prev <= 0 or prev == price:
            return None
        with localcontext() as ctx:
            ctx.prec = 34
            change = price - prev
            pct = (change / prev * 100).quantize(Decimal('0.000001'), rounding=ROUND_HALF_UP)
        return dict(previousClose=prev, absoluteChange=change, changePercent=pct)
    except (ValueError, KeyError, TypeError, OverflowError):
        return None


def google_equity_reference(row, previous, symbol, quote, identity, now):
    """Displayed stock fields use Google's quote, not a different provider total.

    Selection is field-specific: a newer Yahoo price cannot cause an older
    Google cap/change to be presented as new. Retention accepts only Google
    provenance and preserves native cap units before the Asia USD conversion.
    """
    def prior(field):
        meta = previous.get('field_metadata', {}).get(field, {})
        value = previous.get(field)
        if field == 'marketCap' and previous.get('currency') != previous.get('quote_currency'):
            meta = previous.get('native_market_cap_metadata', {})
            value = previous.get('nativeMarketCap')
        if (previous.get('verification_version') == 1 and meta.get('source') == 'Google Finance'
                and meta.get('validation_status') in {'VERIFIED', 'INDICATIVE', 'STALE'}
                and meta.get('source_timestamp') and value is not None):
            return value, deepcopy(meta)
        return None, None

    try:
        if not -120 <= (now-timestamp(quote['retrieved_at'])).total_seconds() <= 300:
            raise ValueError('GOOGLE_RETRIEVAL_NOT_CURRENT')
        out = google_observation(row, symbol, quote, identity, now)
        reason = 'GOOGLE_FIELD_UNAVAILABLE'
        # Use Google's regular-session header percentage verbatim. It can
        # differ slightly from arithmetic using its rounded displayed price.
        if quote.get('reportedChangePercent') is not None:
            value = decimal(quote['reportedChangePercent'])
            out['changePercent'] = value
            out['field_metadata']['changePercent'] = dict(
                validation_status=out['validation_status'], quality='INDICATIVE',
                source='Google Finance', source_timestamp=quote['timestamp'],
                retrieved_at=quote['retrieved_at'], decimal=format(value, 'f'),
                currency=None, verification_sources=[],
                calculation='Google Finance regular-session header daily change; not extended hours',
                input_price=quote['price'], input_previous_close=quote.get('previousClose'))
        recovered = rolled_us_session_change(row, symbol, quote, identity, now)
        if recovered is not None:
            for field, value in recovered.items():
                out[field] = value
                out['field_metadata'][field] = dict(
                    validation_status=out['validation_status'], quality='INDICATIVE',
                    source='Yahoo Finance', source_timestamp=quote['timestamp'],
                    retrieved_at=identity['_retrieved_at'], decimal=format(value, 'f'),
                    currency=None if field == 'changePercent' else 'USD', verification_sources=[],
                    calculation='Matching regular-session quote; Yahoo previous close replaces a reset Google zero header',
                    input_price=quote['price'], input_previous_close=recovered['previousClose'])
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else 'GOOGLE_QUOTE_UNAVAILABLE'
        out = deepcopy(row)
        for field in ('indexValue', 'previousClose', 'absoluteChange', 'changePercent', 'marketCap'):
            out[field] = None
            out.setdefault('field_metadata', {})[field] = {'validation_status':'DATA_UNAVAILABLE', 'reason':reason}

    for field in ('indexValue', 'previousClose', 'absoluteChange', 'changePercent', 'marketCap'):
        value, old = prior(field)
        meta = out.setdefault('field_metadata', {}).get(field, {})
        older = old and meta.get('source_timestamp') and timestamp(meta['source_timestamp']) < timestamp(old['source_timestamp'])
        if old and (out.get(field) is None or older):
            out[field] = value
            out['field_metadata'][field] = dict(old, validation_status='STALE',
                retention_reason='OLDER_GOOGLE_OBSERVATION' if older else reason)
        elif out.get(field) is None:
            out['field_metadata'][field] = dict(validation_status='DATA_UNAVAILABLE', source='Google Finance', reason=reason)
        else:
            out['field_metadata'][field]['reference_policy'] = 'GOOGLE_FINANCE_V1'
        if field == 'marketCap' and out.get(field) is not None:
            out['field_metadata'][field].update(
                valuation_basis='Google Finance reported cap for ' + google_id(symbol, identity) + '; share-class scope not independently verified',
                timestamp_scope='Google quote snapshot; no separate cap-specific timestamp',
                reference='https://www.google.com/finance/quote/' + google_id(symbol, identity))

    price_meta = out['field_metadata']['indexValue']
    if out.get('indexValue') is not None:
        out.update(source='Google Finance', source_timestamp=price_meta['source_timestamp'],
            retrieved_at=price_meta.get('retrieved_at'), verification_version=1,
            validation_status=price_meta['validation_status'], validationStatus=price_meta['validation_status'],
            quote_quality='INDICATIVE', validation_scope='Google Finance reference; not independently verified')
        out['sourceTimestamp'] = out['source_timestamp']
        out['retrievedAt'] = out['retrieved_at']
    elif any(out.get(f) is not None for f in ('marketCap','changePercent')):
        out.update(verification_version=1, validation_status='STALE', validationStatus='STALE')
    out['currency'] = out.get('quote_currency') or identity.get('currency') or previous.get('quote_currency') or previous.get('currency')
    # Remove the old estimate/conversion provenance before recomputing FX from
    # the selected Google native cap. No quarterly-share estimate is substituted.
    for key in ('nativeMarketCap','native_market_cap_metadata','fxRate','fxTimestamp','fx_metadata','last_verified_fx_metadata','fxValidation'):
        out.pop(key, None)
    out['marketCapUSD'] = out['marketCap'] if out['currency'] == 'USD' else None
    out['field_metadata']['marketCapUSD'] = (deepcopy(out['field_metadata']['marketCap'])
        if out['currency'] == 'USD' else {'validation_status':'DATA_UNAVAILABLE', 'reason':'NATIVE_CURRENCY'})
    out['stock_reference_policy'] = 'GOOGLE_FINANCE_V1'
    out.pop('quote_activity', None)
    # An old last-trade timestamp is not itself evidence that refresh failed.
    # Record recent agreement on the SAME regular quote without upgrading the
    # quote's age/status or inventing a new trade time.
    try:
        google_time = timestamp(quote['timestamp'])
        yahoo_time = timestamp(identity['regularMarketTime'])
        google_checked, yahoo_checked = timestamp(quote['retrieved_at']), timestamp(identity['_retrieved_at'])
        zone = ZoneInfo(out['market_timezone'])
        age = (now-google_time).total_seconds()
        if (out['market_status'] == 'OPEN' and identity.get('symbol') == symbol
                and identity.get('quoteType') == 'EQUITY'
                and EXCHANGES.get(identity.get('exchange')) == quote['exchange']
                and identity.get('currency') == quote['currency']
                and issuer_matches(out['name'], identity.get('longName') or identity.get('shortName',''), symbol)
                and all(-120 <= (now-t).total_seconds() <= 300 for t in (google_checked,yahoo_checked))
                and abs((google_time-yahoo_time).total_seconds()) <= 1
                and google_time.astimezone(zone).date() == now.astimezone(zone).date()
                and age > out['quote_policy']['max_quote_age_seconds']
                and out['source_timestamp'] == quote['timestamp']
                and decimal(out['indexValue']) == decimal(quote['price']) == decimal(identity['regularMarketPrice'])
                and decimal(quote['previousClose']) == decimal(identity['regularMarketPreviousClose'])):
            out['quote_activity'] = dict(kind='MATCHING_LAST_REPORTED_TRADE',
                last_trade_timestamp=quote['timestamp'], checked_at=min(google_checked,yahoo_checked).isoformat(),
                trading_date=google_time.astimezone(zone).date().isoformat(),
                sources=['Google Finance','Yahoo Finance'], price=quote['price'],
                previous_close=quote['previousClose'], reported_volume=identity.get('regularMarketVolume'),
                scope='Sources recently returned the same last reported regular-session trade; no claim of a newer trade or independent underlying feeds')
    except (ValueError, KeyError, TypeError, OverflowError):
        pass
    return out


def refresh_markets(payload):
    now = datetime.now(timezone.utc)
    symbols = [r.get('source_symbol') or ('BHARTIARTL.NS' if r['ticker'] == 'BHARTIARTL' else r['ticker'])
               for rows in payload['regions'].values() for r in rows]
    symbols = list(dict.fromkeys(s for s in symbols + ['HKD=X', 'KRW=X'] if s not in {'GC=F', GOLD_ID}))
    if '005930.KS' in symbols:
        symbols.append('005935.KS')
    known = {r.get('source_symbol') or r['ticker']:r for rows in payload['regions'].values() for r in rows}
    equity_symbols = {r.get('source_symbol') or ('BHARTIARTL.NS' if r['ticker'] == 'BHARTIARTL' else r['ticker'])
                      for region in ('us', 'asia', 'india') for r in payload['regions'].get(region, [])}
    def identity(symbol):
        if symbol in quotes:
            return quotes[symbol]
        old = known.get(symbol, {})
        return dict(old, quoteType=old.get('instrument_type'))
    try:
        quotes = yahoo_quotes(symbols)
    except Exception as exc:
        quotes = {}
        print('[market] Yahoo batch unavailable: ' + type(exc).__name__)
    def get_secondary(symbol):
        try:
            identifier = '005935:KRX' if symbol == '005935.KS' else GOOGLE_FUTURES[symbol] if symbol in GOOGLE_FUTURES else google_id(symbol, identity(symbol))
            return symbol, fetch_google(identifier)
        except Exception as exc:
            return symbol, {'error': str(exc) if isinstance(exc, ValueError) else type(exc).__name__}
    with ThreadPoolExecutor(max_workers=6) as pool:
        secondary = dict(pool.map(get_secondary, symbols))
    extras, extra_errors = {}, {}
    samsung_shares, samsung_error = None, None
    with ThreadPoolExecutor(max_workers=2) as pool:
        share_task = pool.submit(fetch_share_counts) if '005930.KS' in symbols else None
        tasks = {s:pool.submit(fetcher) for s,fetcher in
                 [('399001.SZ',fetch_shenzhen), ('TSM',fetch_tsm)] if s in symbols}
        candidates = [s for s in symbols if s not in tasks
                      and needs_nasdaq_cap(s, quotes.get(s, {}), secondary.get(s, {}))]
        # Bound worst-case endpoint delays inside the 240-second refresh budget.
        # Rotate a large conflict set so repeated runs cover every candidate.
        offset = (int(now.timestamp()) // 300 * 4) % len(candidates) if candidates else 0
        for symbol in (candidates[offset:] + candidates[:offset])[:4]:
            tasks[symbol] = pool.submit(fetch_nasdaq_cap, symbol)
        for symbol, task in tasks.items():
            try:
                extras[symbol] = task.result()
            except Exception as exc:
                extra_errors[symbol] = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        if share_task is not None:
            try:
                samsung_shares = share_task.result()
            except Exception as exc:
                samsung_error = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
    attempts = []
    def refresh(row):
        symbol = row.get('source_symbol') or ('BHARTIARTL.NS' if row['ticker'] == 'BHARTIARTL' else row['ticker'])
        if symbol in {'GC=F', GOLD_ID}:
            result = prevent_quote_regression(row, refresh_gold(row))
            attempts.append({'ticker': result['ticker'], 'retrieved_at': now_iso(),
                             'validation_status': result['validation_status'],
                             'reason': result.get('error', {}).get('reason')})
            return result
        reason = 'SOURCE_UNAVAILABLE'
        for attempt in range(2):
            try:
                b = secondary[symbol]
                if symbol in PAIRS:
                    result = freshest_fx(row, symbol, b, quotes.get(symbol, {}), datetime.now(timezone.utc))
                    break
                if 'error' in b:
                    raise ValueError(b['error'])
                if symbol in GOOGLE_FUTURES:
                    result = google_observation(row, symbol, b, identity(symbol), datetime.now(timezone.utc))
                    break
                a = quotes[symbol]
                result = accepted(row, symbol, a, b, datetime.now(timezone.utc))
                if result.get('field_conflicts') and attempt == 0:
                    try:
                        quotes.update(yahoo_quotes([symbol]))
                        secondary[symbol] = fetch_google(google_id(symbol, quotes[symbol]))
                        continue
                    except Exception:
                        pass  # Keep accepted fields, quarantine conflicting fields.
                result = fill_google_fields(result, b, datetime.now(timezone.utc))
                break
            except (ValueError, KeyError, TypeError, OverflowError) as exc:
                reason = str(exc) if isinstance(exc, ValueError) else 'MISSING_SOURCE_FIELDS'
                if attempt == 0 and reason in {'SOURCE_CONFLICT', 'OUTLIER_REQUIRES_ADDITIONAL_VALIDATION'}:
                    try:
                        quotes.update(yahoo_quotes([symbol]))
                        secondary[symbol] = fetch_google(google_id(symbol, quotes[symbol]))
                        continue
                    except Exception:
                        pass
                candidates = []
                if symbol not in PAIRS:
                    try:
                        candidates.append(google_observation(row, symbol, secondary[symbol], identity(symbol), datetime.now(timezone.utc)))
                    except (ValueError,KeyError,TypeError,OverflowError):
                        pass
                    try:
                        candidates.append(yahoo_observation(row, symbol, quotes.get(symbol, {}), datetime.now(timezone.utc)))
                    except (ValueError,KeyError,TypeError,OverflowError):
                        pass
                result = max(candidates, key=lambda item: timestamp(item['source_timestamp'])) if candidates else unavailable(row, reason)
                break
        if symbol in extras:
            try:
                result = apply_free_source(result, symbol, extras[symbol], quotes.get(symbol, {}), datetime.now(timezone.utc))
            except (ValueError, KeyError, TypeError, OverflowError, ZeroDivisionError) as exc:
                extra_errors[symbol] = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
                if symbol not in {'399001.SZ'}:
                    try:
                        result = nasdaq_snapshot(result, symbol, extras[symbol], datetime.now(timezone.utc))
                    except (ValueError, KeyError, TypeError, OverflowError):
                        result = retain_primary_cap(result, row, {'Nasdaq'}, datetime.now(timezone.utc), extra_errors[symbol], force_stale=True)
        if result.get('marketCap') is not None:
            meta = result.setdefault('field_metadata', {}).setdefault('marketCap', {})
            meta['source_check'] = {'nasdaq_requested':symbol in tasks and symbol != '399001.SZ',
                'nasdaq_error':extra_errors.get(symbol),
                'google_market_cap':secondary.get(symbol, {}).get('marketCap'),
                'google_timestamp':secondary.get(symbol, {}).get('timestamp'),
                'yahoo_market_cap':quotes.get(symbol, {}).get('marketCap'),
                'yahoo_timestamp':quotes.get(symbol, {}).get('regularMarketTime'),
                'currency':result.get('quote_currency'), 'checked_at':now_iso()}
            if symbol == '005930.KS':
                meta['valuation_basis'] = 'Provider-reported cap for KRX common listing 005930; preferred-class inclusion unverified'
                meta['share_class_reference'] = 'https://www.samsung.com/global/ir/stock-information/listing-Info/'
            elif symbol == 'TSM':
                meta['listing_basis'] = 'NYSE ADS; one ADS represents five ordinary shares; not a Taiwan-listing USD conversion'
                meta['listing_reference'] = 'https://investor.tsmc.com/sites/ir/sec-filings/2024%2020-F.pdf'
            if result.get('quote_currency') == 'USD' and result.get('marketCapUSD') == result['marketCap']:
                result['field_metadata']['marketCapUSD'] = deepcopy(meta)
        result = prevent_quote_regression(row, result)
        if symbol.endswith('.NS'):
            session_quote = secondary.get(symbol, {})
            try:
                google_observation(result, symbol, session_quote, identity(symbol), datetime.now(timezone.utc))
            except (ValueError, KeyError, TypeError, OverflowError):
                session_quote = None
            annotate_sessions(result, session_quote, datetime.now(timezone.utc))
            try:
                result = indian_google_cap(result, row, symbol, secondary.get(symbol, {}),
                    identity(symbol), datetime.now(timezone.utc))
            except (ValueError, KeyError, TypeError, OverflowError) as exc:
                error = str(exc) if isinstance(exc, ValueError) else 'GOOGLE_CAP_INPUT_UNAVAILABLE'
                result = indian_cap_unavailable(result, row, error, datetime.now(timezone.utc))
                extra_errors[symbol] = error
        elif symbol not in extras and row.get('field_metadata', {}).get('marketCap', {}).get('source') == 'Nasdaq' and result.get('field_metadata', {}).get('marketCap', {}).get('source') != 'Nasdaq':
            current_cap = result.get('field_metadata', {}).get('marketCap', {})
            prior_cap = row['field_metadata']['marketCap']
            if not (current_cap.get('validation_status') == 'VERIFIED'
                    and current_cap.get('source_timestamp') and prior_cap.get('source_timestamp')
                    and timestamp(current_cap['source_timestamp']) >= timestamp(prior_cap['source_timestamp'])):
                result = retain_primary_cap(result, row, {'Nasdaq'}, datetime.now(timezone.utc), 'PRIMARY_CAP_NOT_SELECTED_THIS_CYCLE')
        if symbol == '005930.KS':
            try:
                if samsung_shares is None:
                    raise ValueError(samsung_error or 'SAMSUNG_SHARES_UNAVAILABLE')
                result = freshest_company_cap(result,
                    (secondary.get(symbol, {}), secondary.get('005935.KS', {})),
                    (quotes.get(symbol, {}), quotes.get('005935.KS', {})),
                    samsung_shares, datetime.now(timezone.utc),
                    quote_policy(symbol, result.get('market_status'))['max_quote_age_seconds'])
            except (ValueError, KeyError, TypeError, OverflowError) as exc:
                reason = str(exc) if isinstance(exc, ValueError) else 'SAMSUNG_CAP_INPUT_UNAVAILABLE'
                result = cap_unavailable(result, row, reason)
                extra_errors[symbol] = reason
        if symbol in equity_symbols:
            result = google_equity_reference(result, row, symbol, secondary.get(symbol, {}),
                                             identity(symbol), datetime.now(timezone.utc))
        if symbol in GOOGLE_FUTURES:
            checked = secondary.get(symbol, {})
            reason = checked.get('error')
            status = 'CONFLICT' if reason == 'GOOGLE_FUTURES_SNAPSHOT_CONFLICT' else 'UNAVAILABLE'
            checked_at = now_iso()
            if not reason:
                try:
                    google_observation(row, symbol, checked, identity(symbol), datetime.now(timezone.utc))
                    checked_at = checked['retrieved_at']
                    status = 'OLDER_RESPONSE' if result.get('error', {}).get('reason') == 'OLDER_SOURCE_OBSERVATION' else 'RECEIVED'
                except (ValueError, KeyError, TypeError, OverflowError):
                    pass
            result['futures_source_check'] = dict(status=status, checked_at=checked_at,
                reason=reason, provider='Google Finance')
        if symbol == 'ZS=F':
            result.pop('dated_contract_reference', None)
            reference = soybean_dated_reference(result, quotes.get(symbol, {}), datetime.now(timezone.utc))
            if reference is not None:
                result['dated_contract_reference'] = reference
        attempts.append({'ticker': row['ticker'], 'retrieved_at': now_iso(),
                         'validation_status': result['validation_status'], 'reason': result.get('error', {}).get('reason'),
                         'free_source_error':extra_errors.get(symbol),
                         'field_conflicts': result.get('field_conflicts', [])})
        return result
    fx = {ccy: refresh({'ticker': ccy + '=X', 'name': 'USD/' + ccy}) for ccy in ['HKD', 'KRW']}
    output = deepcopy(payload)
    for region, rows in payload['regions'].items():
        output['regions'][region] = [refresh(row) for row in rows]
        if region == 'asia':
            output['regions'][region] = [convert_usd(row, fx.get(row.get('quote_currency'))) for row in output['regions'][region]]
            for current, previous in zip(output['regions'][region], rows):
                old = previous.get('field_metadata', {}).get('marketCap', {})
                if (current.get('marketCap') is None and previous.get('verification_version') == 1
                        and previous.get('currency') == 'USD' and previous.get('marketCap') is not None
                        and old.get('validation_status') in {'VERIFIED', 'STALE'}):
                    current['marketCap'] = previous['marketCap']
                    current['marketCapUSD'] = previous.get('marketCapUSD')
                    current['currency'] = 'USD'
                    current['field_metadata']['marketCap'] = dict(old, validation_status='STALE', reason='NEW_FX_OR_CAP_UNCONFIRMED')
                    current['last_verified_fx_metadata'] = previous.get('fx_metadata')
    for region in ('us', 'asia', 'india'):
        for row in output['regions'].get(region, []):
            symbol = row.get('source_symbol') or ('BHARTIARTL.NS' if row['ticker'] == 'BHARTIARTL' else row['ticker'])
            google = secondary.get(symbol, {})
            try:
                # Reuse security, exchange, currency and timestamp validation;
                # a merely matching price from an unrelated page is insufficient.
                google_observation(row, symbol, google, identity(symbol), now)
            except (ValueError, KeyError, TypeError, OverflowError):
                google = None
            annotate_sessions(row, google, now)
    apply_region_timezones(output)
    # Retrieval times are execution evidence, not a reason for a Git commit.
    def stable(value):
        if isinstance(value, dict):
            return {k: stable(v) for k,v in value.items() if k not in {'retrieved_at', 'retrievedAt', 'updated'}}
        return [stable(v) for v in value] if isinstance(value, list) else value
    if stable(output) != stable(payload):
        output['updated'] = now_iso()
    # The published refresh heartbeat changes every cycle anyway. Keep actual
    # successful retrieval times even when prices and statuses are unchanged;
    # otherwise company sync labels incorrectly stay at the first observation.
    return output, attempts



