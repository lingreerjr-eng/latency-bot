"""
Polymarket API Client
Find markets, get orderbooks, and monitor odds
"""

import requests
import time
import logging
import json
from typing import Optional, Dict, List
from dataclasses import dataclass
from datetime import datetime, timezone

try:
    from py_clob_client.client import ClobClient
    CLOB_CLIENT_AVAILABLE = True
except ImportError:
    CLOB_CLIENT_AVAILABLE = False

import config

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


@dataclass
class Market:
    """Polymarket market information"""
    condition_id: str
    question: str
    tokens: List[Dict]  # YES and NO token info
    end_time: int
    start_time: int
    volume: float
    active: bool

    def minutes_remaining(self) -> float:
        """Calculate minutes remaining in the window"""
        remaining_seconds = self.end_time - time.time()
        return remaining_seconds / 60

    def minutes_elapsed(self) -> float:
        """Calculate minutes elapsed since start"""
        elapsed_seconds = time.time() - self.start_time
        return elapsed_seconds / 60


@dataclass
class OrderbookSnapshot:
    """Current orderbook state for a token"""
    token_id: str
    best_bid: float  # Best price someone will buy at
    best_ask: float  # Best price someone will sell at
    bid_size: float
    ask_size: float
    spread: float
    timestamp: float


class PolymarketClient:
    """Client for interacting with Polymarket APIs"""

    def __init__(self):
        self.session = requests.Session()
        self.current_market = None
        self.last_market_fetch = 0
        self.clob_client = None
        
        # Initialize official ClobClient for CLOB operations (orderbooks, trading)
        if CLOB_CLIENT_AVAILABLE:
            try:
                # Initialize ClobClient - can work without auth for read-only operations
                if config.PROXY_WALLET_PRIVATE_KEY:
                    # Authenticated client
                    self.clob_client = ClobClient(
                        host=config.POLYMARKET_CLOB,
                        chain_id=config.POLYGON_CHAIN_ID,
                        key=config.PROXY_WALLET_PRIVATE_KEY,
                        funder=config.POLYMARKET_FUNDER_ADDRESS or config.POLYMARKET_WALLET_ADDRESS
                    )
                    # Set API credentials if available
                    if config.POLYMARKET_API_KEY:
                        try:
                            api_creds = self.clob_client.create_or_derive_api_creds()
                            self.clob_client.set_api_creds(api_creds)
                        except Exception as e:
                            logger.warning(f"⚠️ Could not set ClobClient API credentials: {e}")
                    logger.info("✅ ClobClient initialized (authenticated)")
                else:
                    # Read-only client (no auth needed for public endpoints)
                    self.clob_client = ClobClient(host=config.POLYMARKET_CLOB)
                    logger.info("✅ ClobClient initialized (read-only)")
            except Exception as e:
                logger.warning(f"⚠️ Could not initialize ClobClient: {e}")
                logger.warning("   Falling back to raw API calls")
                self.clob_client = None
        else:
            logger.warning("⚠️ py-clob-client not available - using raw API calls")
        
        # Set up authentication for Gamma API (market discovery) - try API key first, then wallet-based
        if config.POLYMARKET_API_KEY:
            # Option 1: API Key-based authentication
            self.session.headers.update({
                'Authorization': f'Bearer {config.POLYMARKET_API_KEY}',
                'X-API-Key': config.POLYMARKET_API_KEY,
            })
            logger.info("✅ Polymarket API authentication configured (API Key)")
        elif config.POLYMARKET_WALLET_ADDRESS and config.PROXY_WALLET_PRIVATE_KEY:
            # Option 2: Wallet-based authentication
            # Use wallet address and private key for authentication
            # Note: Some endpoints may require signed requests with the private key
            wallet_address = config.POLYMARKET_WALLET_ADDRESS
            funder_address = config.POLYMARKET_FUNDER_ADDRESS or wallet_address
            
            # For wallet-based auth, we may need to sign requests
            # For now, we'll use wallet address in headers where supported
            self.session.headers.update({
                'X-Wallet-Address': wallet_address,
                'X-Funder-Address': funder_address,
            })
            logger.info(f"✅ Polymarket API authentication configured (Wallet: {wallet_address[:10]}...)")
            logger.info(f"   Funder Address: {funder_address[:10]}...")
        else:
            logger.warning("⚠️ No Polymarket authentication found - some endpoints may require authentication")
            logger.warning("   Either set POLYMARKET_API_KEY or POLYMARKET_WALLET_ADDRESS + PROXY_WALLET_PRIVATE_KEY")

    def _matches_btc_15min_question(self, question: str) -> bool:
        """
        Check if question matches Bitcoin 15-minute Up/Down pattern
        Matches: "Bitcoin Up or Down - 15 minute", "BTC Up or Down - 15m", etc.
        """
        if not question:
            return False
        q_lower = question.lower()
        has_bitcoin = 'bitcoin' in q_lower or 'btc' in q_lower
        has_up_down = 'up' in q_lower and 'down' in q_lower
        has_15 = '15' in q_lower or '15m' in q_lower or 'fifteen' in q_lower
        return has_bitcoin and has_up_down and has_15
    
    def _parse_timestamp(self, date_str) -> int:
        """Parse timestamp from various date formats"""
        if not date_str:
            return 0
        try:
            if isinstance(date_str, (int, float)):
                return int(date_str)
            if isinstance(date_str, str):
                # Try ISO format
                dt = datetime.fromisoformat(date_str.replace('Z', '+00:00'))
                return int(dt.timestamp())
        except Exception:
            pass
        return 0
    
    def _is_valid_btc_15min_market(self, market_data: dict, current_time: float, window_start_time: int) -> bool:
        """
        Validate if market is a valid current BTC 15-minute market
        Checks: question text, active status, time window
        """
        # Check question text
        question = market_data.get('question', '') or market_data.get('title', '')
        if not self._matches_btc_15min_question(question):
            return False
        
        # Check active status
        if not market_data.get('active', False) or market_data.get('closed', False):
            return False
        
        # Check time window
        start_time = self._parse_timestamp(
            market_data.get('startDate') or 
            market_data.get('start_date_iso') or 
            market_data.get('start_date')
        )
        end_time = self._parse_timestamp(
            market_data.get('endDate') or 
            market_data.get('end_date_iso') or 
            market_data.get('end_date')
        )
        
        if start_time <= 0 or end_time <= 0:
            return False
        
        # Market must be currently active
        if not (start_time <= current_time <= end_time):
            return False
        
        # Market start should be within current window (2 minute tolerance)
        time_diff = abs(start_time - window_start_time)
        return time_diff <= 120  # 2 minutes tolerance

    def find_current_btc_15min_market(self) -> Optional[Market]:
        """
        Find the currently active BTC 15-minute Up/Down market
        
        According to Polymarket docs:
        - Use /events endpoint with active=true&closed=false
        - Events contain markets
        - Filter by slug pattern: btc-updown-15m-{timestamp}
        """
        # Cache market lookup for 60 seconds
        if self.current_market and time.time() - self.last_market_fetch < 60:
            # Check if still active
            if self.current_market.minutes_remaining() > 0:
                return self.current_market

        try:
            # Calculate current 15-minute window start time in UTC
            # Markets use UTC timestamps in the slug (e.g., btc-updown-15m-1767658500)
            # time.time() returns UTC seconds since epoch, so we can work directly with it
            current_time = time.time()
            # Round down to nearest 15 minutes (900 seconds)
            window_start_time = int((current_time // 900) * 900)
            window_end_time = window_start_time + 900  # 15 minutes = 900 seconds
            current_timestamp = int(current_time)
            
            # #region agent log
            with open(config.DEBUG_LOG_PATH, 'a') as f:
                f.write(json.dumps({"sessionId":"debug-session","runId":"initial","hypothesisId":"A","location":"polymarket_client.py:220","message":"Market search started","data":{"current_time":current_time,"window_start_time":window_start_time,"window_end_time":window_end_time,"current_timestamp":current_timestamp},"timestamp":int(time.time()*1000)})+"\n")
            # #endregion

            slugs_to_try = [
                f"btc-updown-15m-{window_start_time}",        # Current window (try first)
                f"btc-updown-15m-{window_start_time - 900}",  # Previous 15-min window (in case we're at start)
                f"btc-updown-15m-{window_start_time + 900}",  # Next 15-min window (in case market created early)
            ]
            
            # #region agent log
            with open(config.DEBUG_LOG_PATH, 'a') as f:
                current_utc = datetime.now(timezone.utc)
                f.write(json.dumps({"sessionId":"debug-session","runId":"initial","hypothesisId":"A","location":"polymarket_client.py:227","message":"Slugs to try","data":{"slugs_to_try":slugs_to_try,"current_utc_time":current_utc.isoformat(),"window_start_utc":datetime.fromtimestamp(window_start_time, tz=timezone.utc).isoformat()},"timestamp":int(time.time()*1000)})+"\n")
            # #endregion
            
            # STRATEGY 1: Use official ClobClient.get_markets() to find markets by question text
            if self.clob_client:
                try:
                    # #region agent log
                    with open(config.DEBUG_LOG_PATH, 'a') as f:
                        f.write(json.dumps({"sessionId":"debug-session","runId":"initial","hypothesisId":"H","location":"polymarket_client.py:232","message":"Using ClobClient.get_markets()","data":{},"timestamp":int(time.time()*1000)})+"\n")
                    # #endregion
                    
                    markets = self.clob_client.get_markets()
                    
                    # #region agent log
                    with open(config.DEBUG_LOG_PATH, 'a') as f:
                        f.write(json.dumps({"sessionId":"debug-session","runId":"initial","hypothesisId":"H","location":"polymarket_client.py:237","message":"ClobClient.get_markets() response","data":{"markets_count":len(markets) if markets else 0},"timestamp":int(time.time()*1000)})+"\n")
                    # #endregion
                    
                    if markets:
                        # Filter for Bitcoin 15-minute Up/Down markets
                        for market_data in markets:
                            # Use validation helper
                            if self._is_valid_btc_15min_market(market_data, current_time, window_start_time):
                                # Parse market data
                                question = market_data.get('question', '') or market_data.get('title', '')
                                condition_id = market_data.get('condition_id', '') or market_data.get('conditionId', '')
                                
                                # Get tokens from market data
                                tokens = market_data.get('tokens', []) or market_data.get('outcomes', [])
                                
                                start_time = self._parse_timestamp(
                                    market_data.get('startDate') or 
                                    market_data.get('start_date_iso') or 
                                    market_data.get('start_date')
                                )
                                end_time = self._parse_timestamp(
                                    market_data.get('endDate') or 
                                    market_data.get('end_date_iso') or 
                                    market_data.get('end_date')
                                )
                                
                                market = Market(
                                    condition_id=condition_id,
                                    question=question,
                                    tokens=tokens if isinstance(tokens, list) else [],
                                    end_time=end_time,
                                    start_time=start_time,
                                    volume=float(market_data.get('volume', 0) or market_data.get('volumeNum', 0)),
                                    active=market_data.get('active', False)
                                )
                                
                                elapsed = market.minutes_elapsed()
                                remaining = market.minutes_remaining()
                                
                                if remaining > 0:
                                    self.current_market = market
                                    self.last_market_fetch = time.time()
                                    logger.info(f"📊 Found market via ClobClient: {market.question}")
                                    logger.info(f"   ⏰ {remaining:.1f} min remaining, {elapsed:.1f} min elapsed")
                                    return market
                except Exception as e:
                    # #region agent log
                    with open(config.DEBUG_LOG_PATH, 'a') as f:
                        f.write(json.dumps({"sessionId":"debug-session","runId":"initial","hypothesisId":"H","location":"polymarket_client.py:270","message":"ClobClient.get_markets() exception","data":{"error":str(e)},"timestamp":int(time.time()*1000)})+"\n")
                    # #endregion
                    logger.warning(f"⚠️ ClobClient.get_markets() failed: {e}, falling back to Gamma API")
            
            # STRATEGY 2: Try direct slug fetch (Gamma API)
            # Try current window slug first (most likely to exist)
            for market_slug in slugs_to_try:
                # #region agent log
                with open(config.DEBUG_LOG_PATH, 'a') as f:
                    f.write(json.dumps({"sessionId":"debug-session","runId":"initial","hypothesisId":"G","location":"polymarket_client.py:244","message":"Trying direct slug fetch","data":{"slug":market_slug},"timestamp":int(time.time()*1000)})+"\n")
                # #endregion
                # Try fetching market by slug using Gamma API
                # Endpoint: GET /markets/{slug}
                try:
                    market_url = f"{config.POLYMARKET_GAMMA}/markets/{market_slug}"
                    response = self.session.get(market_url, timeout=5)
                    
                    # #region agent log
                    with open(config.DEBUG_LOG_PATH, 'a') as f:
                        f.write(json.dumps({"sessionId":"debug-session","runId":"initial","hypothesisId":"G","location":"polymarket_client.py:250","message":"Direct slug fetch response","data":{"slug":market_slug,"status_code":response.status_code},"timestamp":int(time.time()*1000)})+"\n")
                    # #endregion
                    
                    if response.status_code == 200:
                        market_data = response.json()
                        
                        # #region agent log
                        with open(config.DEBUG_LOG_PATH, 'a') as f:
                            f.write(json.dumps({"sessionId":"debug-session","runId":"initial","hypothesisId":"G","location":"polymarket_client.py:253","message":"Direct slug fetch success","data":{"slug":market_slug,"has_data":market_data is not None,"question":market_data.get('question','')[:50] if market_data else None},"timestamp":int(time.time()*1000)})+"\n")
                        # #endregion
                        
                        # Parse the market
                        if market_data:
                            end_date_raw = market_data.get('end_date_iso') or market_data.get('endDate') or market_data.get('end_date')
                            start_date_raw = market_data.get('start_date_iso') or market_data.get('startDate') or market_data.get('start_date')
                            
                            end_time_parsed = 0
                            start_time_parsed = 0
                            try:
                                if isinstance(end_date_raw, str):
                                    dt = datetime.fromisoformat(end_date_raw.replace('Z', '+00:00'))
                                    end_time_parsed = int(dt.timestamp())
                                elif isinstance(end_date_raw, (int, float)):
                                    end_time_parsed = int(end_date_raw)
                                
                                if isinstance(start_date_raw, str):
                                    dt = datetime.fromisoformat(start_date_raw.replace('Z', '+00:00'))
                                    start_time_parsed = int(dt.timestamp())
                                elif isinstance(start_date_raw, (int, float)):
                                    start_time_parsed = int(start_date_raw)
                            except Exception as parse_err:
                                # #region agent log
                                with open(config.DEBUG_LOG_PATH, 'a') as f:
                                    f.write(json.dumps({"sessionId":"debug-session","runId":"initial","hypothesisId":"G","location":"polymarket_client.py:270","message":"Date parse error in direct fetch","data":{"error":str(parse_err)},"timestamp":int(time.time()*1000)})+"\n")
                                # #endregion
                                continue
                            
                            # #region agent log
                            with open(config.DEBUG_LOG_PATH, 'a') as f:
                                f.write(json.dumps({"sessionId":"debug-session","runId":"initial","hypothesisId":"G","location":"polymarket_client.py:275","message":"Direct fetch time check","data":{"start_time_parsed":start_time_parsed,"end_time_parsed":end_time_parsed,"current_timestamp":current_timestamp,"window_start_time":window_start_time,"time_diff":abs(start_time_parsed - window_start_time) if start_time_parsed > 0 else None,"is_current":start_time_parsed > 0 and abs(start_time_parsed - window_start_time) <= 60 and end_time_parsed > current_timestamp},"timestamp":int(time.time()*1000)})+"\n")
                            # #endregion
                            
                            # Use validation helper to check if this is a valid BTC 15-minute market
                            if self._is_valid_btc_15min_market(market_data, current_time, window_start_time):
                                    market = Market(
                                        condition_id=market_data.get('condition_id') or market_data.get('conditionId', ''),
                                        question=market_data.get('question', ''),
                                        tokens=market_data.get('tokens', []),
                                        end_time=end_time_parsed,
                                        start_time=start_time_parsed,
                                        volume=float(market_data.get('volume', 0)),
                                        active=market_data.get('active', False)
                                    )
                                    
                                    elapsed = market.minutes_elapsed()
                                    remaining = market.minutes_remaining()
                                    
                                    if remaining > 0:
                                        self.current_market = market
                                        self.last_market_fetch = time.time()
                                        logger.info(f"📊 Found market: {market.question}")
                                        logger.info(f"   ⏰ {remaining:.1f} min remaining, {elapsed:.1f} min elapsed")
                                        return market
                    elif response.status_code == 404:
                        # Market doesn't exist for this slug, try next
                        continue
                    else:
                        continue
                except Exception as e:
                    # #region agent log
                    with open(config.DEBUG_LOG_PATH, 'a') as f:
                        f.write(json.dumps({"sessionId":"debug-session","runId":"initial","hypothesisId":"G","location":"polymarket_client.py:310","message":"Direct slug fetch exception","data":{"slug":market_slug,"error":str(e)},"timestamp":int(time.time()*1000)})+"\n")
                    # #endregion
                    continue
            
            # STRATEGY 2: Use /events endpoint with tag filtering (fallback if direct fetch fails)
            # Use /events endpoint with tag filtering (per web search results)
            # Try multiple approaches: by tags, then by slug pattern
            events_url = f"{config.POLYMARKET_GAMMA}/events"
            
            # Strategy 1: Filter by tags (Bitcoin and 15M)
            tag_params = [
                {"active": True, "closed": False, "limit": 200},
                # Try tag_id if API supports it
                {"active": True, "closed": False, "limit": 200, "tag": "Bitcoin"},
                {"active": True, "closed": False, "limit": 200, "tag": "15M"},
            ]
            
            events_found = []
            for params_events in tag_params:
                try:
                    response_events = self.session.get(events_url, params=params_events, timeout=10)
                    # #region agent log
                    with open(config.DEBUG_LOG_PATH, 'a') as f:
                        f.write(json.dumps({"sessionId":"debug-session","runId":"initial","hypothesisId":"B","location":"polymarket_client.py:138","message":"Events API request","data":{"url":events_url,"params":str(params_events),"status_code":response_events.status_code},"timestamp":int(time.time()*1000)})+"\n")
                    # #endregion
                    if response_events.status_code == 200:
                        events = response_events.json()
                        # #region agent log
                        with open(config.DEBUG_LOG_PATH, 'a') as f:
                            sample_events = []
                            if isinstance(events, list):
                                for evt in events[:5]:  # First 5 events
                                    sample_events.append({
                                        "slug": evt.get('slug', '')[:50],
                                        "question": evt.get('question', '')[:50],
                                        "tags": [str(t)[:30] for t in evt.get('tags', [])[:3]],
                                        "markets_count": len(evt.get('markets', []))
                                    })
                            f.write(json.dumps({"sessionId":"debug-session","runId":"initial","hypothesisId":"B","location":"polymarket_client.py:142","message":"Events API response","data":{"events_count":len(events) if isinstance(events, list) else 0,"is_list":isinstance(events, list),"sample_events":sample_events},"timestamp":int(time.time()*1000)})+"\n")
                        # #endregion
                        if isinstance(events, list) and len(events) > 0:
                            events_found = events
                            break
                except Exception as e:
                    # #region agent log
                    with open(config.DEBUG_LOG_PATH, 'a') as f:
                        f.write(json.dumps({"sessionId":"debug-session","runId":"initial","hypothesisId":"B","location":"polymarket_client.py:145","message":"Events API exception","data":{"error":str(e)},"timestamp":int(time.time()*1000)})+"\n")
                    # #endregion
                    continue
            
            # Now search through events and their markets for BTC 15m pattern
            if events_found:
                # #region agent log
                with open(config.DEBUG_LOG_PATH, 'a') as f:
                    f.write(json.dumps({"sessionId":"debug-session","runId":"initial","hypothesisId":"C","location":"polymarket_client.py:148","message":"Searching events for BTC 15m","data":{"events_count":len(events_found),"slugs_to_try":slugs_to_try},"timestamp":int(time.time()*1000)})+"\n")
                # #endregion
                for event_data in events_found:
                    # Check event tags for Bitcoin and 15M
                    event_tags = event_data.get('tags', [])
                    tag_names = []
                    for tag in event_tags:
                        if isinstance(tag, dict):
                            tag_names.append(tag.get('name', '').lower())
                        else:
                            tag_names.append(str(tag).lower())
                    
                    has_bitcoin = any('bitcoin' in t or 'btc' in t for t in tag_names)
                    has_15m = any('15m' in t or '15' in t or 'fifteen' in t for t in tag_names)
                    
                    # Check event slug
                    event_slug = event_data.get('slug', '').lower()
                    event_matches_slug = any(slug.lower() in event_slug for slug in slugs_to_try)
                    
                    # Get markets from event (events may have markets nested)
                    markets = event_data.get('markets', [])
                    
                    # #region agent log
                    with open(config.DEBUG_LOG_PATH, 'a') as f:
                        f.write(json.dumps({"sessionId":"debug-session","runId":"initial","hypothesisId":"C","location":"polymarket_client.py:170","message":"Checking event","data":{"event_slug":event_slug[:60],"has_bitcoin":has_bitcoin,"has_15m":has_15m,"event_matches_slug":event_matches_slug,"markets_count":len(markets),"tag_names":tag_names[:5]},"timestamp":int(time.time()*1000)})+"\n")
                    # #endregion
                    
                    # Check if event matches BTC 15m criteria
                    if (has_bitcoin and has_15m) or event_matches_slug or 'btc-updown-15m' in event_slug:
                        # Check markets within this event
                        for market_data in markets:
                            market_slug_check = market_data.get('slug', '').lower()
                            
                            # Check if market slug matches our pattern
                            matches_slug = any(slug.lower() in market_slug_check for slug in slugs_to_try) or 'btc-updown-15m' in market_slug_check
                            
                            # Also check market tags
                            market_tags = market_data.get('tags', [])
                            market_tag_names = []
                            for tag in market_tags:
                                if isinstance(tag, dict):
                                    market_tag_names.append(tag.get('name', '').lower())
                                else:
                                    market_tag_names.append(str(tag).lower())
                            
                            market_has_bitcoin = any('bitcoin' in t or 'btc' in t for t in market_tag_names)
                            market_has_15m = any('15m' in t or '15' in t for t in market_tag_names)
                            
                            # Use validation helper to check if this is a valid BTC 15-minute market
                            if self._is_valid_btc_15min_market(market_data, current_time, window_start_time):
                                # #region agent log
                                with open(config.DEBUG_LOG_PATH, 'a') as f:
                                    f.write(json.dumps({"sessionId":"debug-session","runId":"initial","hypothesisId":"D","location":"polymarket_client.py:488","message":"Valid BTC 15m market found in events","data":{"market_slug":market_slug_check[:60]},"timestamp":int(time.time()*1000)})+"\n")
                                # #endregion
                                
                                # Parse timestamps
                                start_time_parsed = self._parse_timestamp(
                                    market_data.get('start_date_iso') or 
                                    market_data.get('startDate') or 
                                    market_data.get('start_date')
                                )
                                end_time_parsed = self._parse_timestamp(
                                    market_data.get('end_date_iso') or 
                                    market_data.get('endDate') or 
                                    market_data.get('end_date')
                                )
                                
                                if start_time_parsed > 0 and end_time_parsed > 0:
                                        market = Market(
                                            condition_id=market_data.get('condition_id') or market_data.get('conditionId', ''),
                                            question=market_data.get('question', '') or event_data.get('question', ''),
                                            tokens=market_data.get('tokens', []),
                                            end_time=end_time_parsed,
                                            start_time=start_time_parsed,
                                            volume=float(market_data.get('volume', 0)),
                                            active=market_data.get('active', False)
                                        )
                                        
                                        elapsed = market.minutes_elapsed()
                                        remaining = market.minutes_remaining()
                                        
                                        # #region agent log
                                        with open(config.DEBUG_LOG_PATH, 'a') as f:
                                            f.write(json.dumps({"sessionId":"debug-session","runId":"initial","hypothesisId":"D","location":"polymarket_client.py:236","message":"Market created","data":{"elapsed":elapsed,"remaining":remaining,"question":market.question[:50]},"timestamp":int(time.time()*1000)})+"\n")
                                        # #endregion
                                        
                                        if remaining > 0:
                                            self.current_market = market
                                            self.last_market_fetch = time.time()
                                            logger.info(f"📊 Found market: {market.question}")
                                            logger.info(f"   ⏰ {remaining:.1f} min remaining, {elapsed:.1f} min elapsed")
                                            return market
                                        else:
                                            # #region agent log
                                            with open(config.DEBUG_LOG_PATH, 'a') as f:
                                                f.write(json.dumps({"sessionId":"debug-session","runId":"initial","hypothesisId":"D","location":"polymarket_client.py:241","message":"Market expired","data":{"remaining":remaining},"timestamp":int(time.time()*1000)})+"\n")
                                            # #endregion
            
            # STRATEGY 3: Try alternative endpoint: /event/{slug} (based on polymarket.com/event/{slug} URL pattern)
            for event_slug in slugs_to_try:
                try:
                    # Try /event endpoint
                    event_url = f"{config.POLYMARKET_GAMMA}/event/{event_slug}"
                    response = self.session.get(event_url, timeout=5)
                    
                    if response.status_code == 200:
                        event_data = response.json()
                        # Event endpoint might return different structure, check if it has markets
                        if isinstance(event_data, dict) and 'markets' in event_data:
                            market_data = event_data['markets'][0] if event_data['markets'] else None
                        elif isinstance(event_data, dict):
                            market_data = event_data
                        else:
                            market_data = None
                        
                        if market_data:
                            # Parse same as before
                            end_date_raw = market_data.get('end_date_iso') or market_data.get('endDate') or market_data.get('end_date')
                            start_date_raw = market_data.get('start_date_iso') or market_data.get('startDate') or market_data.get('start_date')
                            
                            end_time_parsed = 0
                            start_time_parsed = 0
                            try:
                                if isinstance(end_date_raw, str):
                                    dt = datetime.fromisoformat(end_date_raw.replace('Z', '+00:00'))
                                    end_time_parsed = int(dt.timestamp())
                                elif isinstance(end_date_raw, (int, float)):
                                    end_time_parsed = int(end_date_raw)
                                
                                if isinstance(start_date_raw, str):
                                    dt = datetime.fromisoformat(start_date_raw.replace('Z', '+00:00'))
                                    start_time_parsed = int(dt.timestamp())
                                elif isinstance(start_date_raw, (int, float)):
                                    start_time_parsed = int(start_date_raw)
                            except Exception:
                                pass
                            
                            if start_time_parsed > 0:
                                market = Market(
                                    condition_id=market_data.get('condition_id') or market_data.get('conditionId', ''),
                                    question=market_data.get('question', ''),
                                    tokens=market_data.get('tokens', []),
                                    end_time=end_time_parsed,
                                    start_time=start_time_parsed,
                                    volume=float(market_data.get('volume', 0)),
                                    active=market_data.get('active', False)
                                )
                                
                                elapsed = market.minutes_elapsed()
                                remaining = market.minutes_remaining()
                                
                                if remaining > 0:
                                    self.current_market = market
                                    self.last_market_fetch = time.time()
                                    logger.info(f"📊 Found market: {market.question}")
                                    logger.info(f"   ⏰ {remaining:.1f} min remaining, {elapsed:.1f} min elapsed")
                                    return market
                except Exception as e:
                    continue

            # Fallback: Search for BTC 15-minute markets using Gamma API
            # The API returns old markets, so we need to search more specifically
            # Try searching by slug pattern or tags
            search_url = f"{config.POLYMARKET_GAMMA}/markets"
            current_timestamp = int(time.time())
            
            # Try multiple search strategies
            search_strategies = [
                # Strategy 1: Search with slug pattern
                {"slug": "btc-updown-15m", "active": True, "limit": 100},
                # Strategy 2: Search with tags (if API supports it)
                {"tags": "bitcoin", "active": True, "limit": 100},
                # Strategy 3: Just get active markets and filter
                {"active": True, "limit": 500},
            ]
            
            markets = []
            for params in search_strategies:
                try:
                    response = self.session.get(search_url, params=params, timeout=10)
                    if response.status_code == 200:
                        markets_result = response.json()
                        if isinstance(markets_result, list) and len(markets_result) > 0:
                            markets = markets_result
                            break
                except Exception as e:
                    continue
            
            # If no markets found with strategies, use default
            if not markets:
                params = {"active": True, "limit": 500}
                response = self.session.get(search_url, params=params, timeout=10)
                response.raise_for_status()
                markets = response.json()

            # Filter for BTC 15-min markets
            btc_markets_found = 0
            for market_data in markets:
                # First check if market is actually active and not closed
                is_active = market_data.get('active', False)
                is_closed = market_data.get('closed', False) or market_data.get('resolved', False)
                
                # Check end date to filter out old markets
                end_date_raw = market_data.get('end_date_iso') or market_data.get('endDate') or market_data.get('end_date')
                start_date_raw = market_data.get('start_date_iso') or market_data.get('startDate') or market_data.get('start_date')
                
                end_time_parsed = 0
                start_time_parsed = 0
                try:
                    if isinstance(end_date_raw, str):
                        dt = datetime.fromisoformat(end_date_raw.replace('Z', '+00:00'))
                        end_time_parsed = int(dt.timestamp())
                    elif isinstance(end_date_raw, (int, float)):
                        end_time_parsed = int(end_date_raw)
                    
                    if isinstance(start_date_raw, str):
                        dt = datetime.fromisoformat(start_date_raw.replace('Z', '+00:00'))
                        start_time_parsed = int(dt.timestamp())
                    elif isinstance(start_date_raw, (int, float)):
                        start_time_parsed = int(start_date_raw)
                except Exception as parse_err:
                    # #region agent log
                    with open(config.DEBUG_LOG_PATH, 'a') as f:
                        f.write(json.dumps({"sessionId":"debug-session","runId":"initial","hypothesisId":"F","location":"polymarket_client.py:430","message":"Date parse error in fallback","data":{"error":str(parse_err)},"timestamp":int(time.time()*1000)})+"\n")
                    # #endregion
                    pass
                
                # #region agent log
                with open(config.DEBUG_LOG_PATH, 'a') as f:
                    f.write(json.dumps({"sessionId":"debug-session","runId":"initial","hypothesisId":"F","location":"polymarket_client.py:445","message":"Market time check in fallback","data":{"start_time_parsed":start_time_parsed,"end_time_parsed":end_time_parsed,"current_timestamp":current_timestamp,"is_active":is_active,"is_closed":is_closed,"has_ended":end_time_parsed > 0 and end_time_parsed < current_timestamp,"is_current_window":start_time_parsed > 0 and abs(start_time_parsed - window_start_time) < 900},"timestamp":int(time.time()*1000)})+"\n")
                # #endregion
                
                # CRITICAL: Skip if market has ended (more strict check)
                if end_time_parsed > 0 and end_time_parsed < current_timestamp:
                    continue
                
                # CRITICAL: Skip if market is closed or not active
                if is_closed or not is_active:
                    continue
                
                # CRITICAL: Only accept markets that are in the current 15-minute window
                # Check if start_time is within the current window (with tolerance)
                if start_time_parsed > 0:
                    time_diff = abs(start_time_parsed - window_start_time)
                    # Market must start within current window (allow 1 minute tolerance)
                    if time_diff > 60:  # More than 1 minute off = not current window
                        continue
                
                # Check if it's a BTC Up/Down 15m market by multiple criteria
                slug = market_data.get('slug', '').lower()
                question = market_data.get('question', '').lower()
                question_original = market_data.get('question', '')
                tags = market_data.get('tags', [])
                
                # Extract tag names
                tag_names = []
                for tag in tags:
                    if isinstance(tag, dict):
                        tag_names.append(tag.get('name', '').lower())
                    else:
                        tag_names.append(str(tag).lower())
                
                # Check by tags (per web search: markets have tags like ["Bitcoin", "15M", "Up or Down"])
                has_bitcoin_tag = any('bitcoin' in t or 'btc' in t for t in tag_names)
                has_15m_tag = any('15m' in t or '15' in t for t in tag_names)
                has_updown_tag = any('up' in t and 'down' in t or 'up/down' in t or 'up or down' in t for t in tag_names)
                
                # Check by slug pattern
                has_btc_slug = 'btc-updown-15m' in slug or 'btc-up-down-15m' in slug
                
                # Check by question text
                has_btc_question = ('btc' in question or 'bitcoin' in question) and ('up' in question and 'down' in question) and ('15' in question or '15m' in slug)
                
                # Must match BTC 15m criteria
                is_btc_updown_15m = (has_bitcoin_tag and has_15m_tag) or has_btc_slug or has_btc_question
                
                if not is_btc_updown_15m:
                    continue
                
                btc_markets_found += 1

                # We already checked if it's BTC Up/Down 15m market above
                # Continue with parsing if it matches
                # Parse start date (end date already parsed above)
                start_date_raw = market_data.get('start_date_iso') or market_data.get('startDate') or market_data.get('start_date')
                
                start_time_parsed = 0
                try:
                    if isinstance(start_date_raw, str):
                        dt = datetime.fromisoformat(start_date_raw.replace('Z', '+00:00'))
                        start_time_parsed = int(dt.timestamp())
                    elif isinstance(start_date_raw, (int, float)):
                        start_time_parsed = int(start_date_raw)
                except Exception as parse_err:
                    continue

                # Use validation helper to check if this is a valid BTC 15-minute market
                if self._is_valid_btc_15min_market(market_data, current_time, window_start_time):
                    # #region agent log
                    with open(config.DEBUG_LOG_PATH, 'a') as f:
                        f.write(json.dumps({"sessionId":"debug-session","runId":"initial","hypothesisId":"F","location":"polymarket_client.py:770","message":"Valid BTC 15m market found in fallback","data":{"slug":slug[:50]},"timestamp":int(time.time()*1000)})+"\n")
                    # #endregion
                    
                    if start_time_parsed > 0:
                    market = Market(
                        condition_id=market_data.get('condition_id') or market_data.get('conditionId', ''),
                        question=market_data.get('question', ''),
                        tokens=market_data.get('tokens', []),
                        end_time=end_time_parsed,
                        start_time=start_time_parsed,
                        volume=float(market_data.get('volume', 0)),
                        active=market_data.get('active', False)
                    )

                    # Verify it's in the tradeable window
                    elapsed = market.minutes_elapsed()
                    remaining = market.minutes_remaining()

                    # Accept market if it's active and within reasonable time bounds
                    if remaining > 0 and elapsed >= 0:
                        self.current_market = market
                        self.last_market_fetch = time.time()

                        logger.info(f"📊 Found market: {market.question}")
                        logger.info(f"   ⏰ {remaining:.1f} min remaining, {elapsed:.1f} min elapsed")

                        return market

            # #region agent log
            with open(config.DEBUG_LOG_PATH, 'a') as f:
                f.write(json.dumps({"sessionId":"debug-session","runId":"initial","hypothesisId":"E","location":"polymarket_client.py:572","message":"No market found summary","data":{"btc_markets_found":btc_markets_found,"total_markets":len(markets) if 'markets' in locals() else 0,"events_searched":len(events_found) if 'events_found' in locals() else 0},"timestamp":int(time.time()*1000)})+"\n")
            # #endregion
            logger.warning(f"⚠️ No active BTC 15-min market found in tradeable window (checked {btc_markets_found} BTC markets from {len(markets)} total)")
            return None

        except Exception as e:
            logger.error(f"❌ Error finding market: {e}")
            import traceback
            logger.error(traceback.format_exc())
            return None

    def get_orderbook(self, token_id: str) -> Optional[OrderbookSnapshot]:
        """
        Get current orderbook for a token using official ClobClient or fallback to raw API
        
        Returns best bid/ask prices
        """
        try:
            # Try using official ClobClient first
            if self.clob_client:
                try:
                    book = self.clob_client.get_orderbook(token_id)
                    
                    if book and 'bids' in book and 'asks' in book:
                        bids = book.get('bids', [])
                        asks = book.get('asks', [])
                        
                        if not bids or not asks:
                            logger.warning(f"⚠️ Empty orderbook for token {token_id}")
                            return None
                        
                        # Best bid (highest price buyers will pay)
                        best_bid = float(bids[0]['price'])
                        bid_size = float(bids[0]['size'])
                        
                        # Best ask (lowest price sellers will accept)
                        best_ask = float(asks[0]['price'])
                        ask_size = float(asks[0]['size'])
                        
                        spread = best_ask - best_bid
                        
                        snapshot = OrderbookSnapshot(
                            token_id=token_id,
                            best_bid=best_bid,
                            best_ask=best_ask,
                            bid_size=bid_size,
                            ask_size=ask_size,
                            spread=spread,
                            timestamp=time.time()
                        )
                        
                        return snapshot
                except Exception as e:
                    logger.warning(f"⚠️ ClobClient.get_orderbook() failed: {e}, falling back to raw API")
            
            # Fallback to raw API call
            url = f"{config.POLYMARKET_CLOB}/book"
            params = {"token_id": token_id}

            response = self.session.get(url, params=params, timeout=3)
            response.raise_for_status()
            data = response.json()

            # Parse bids and asks
            bids = data.get('bids', [])
            asks = data.get('asks', [])

            if not bids or not asks:
                logger.warning(f"⚠️ Empty orderbook for token {token_id}")
                return None

            # Best bid (highest price buyers will pay)
            best_bid = float(bids[0]['price'])
            bid_size = float(bids[0]['size'])

            # Best ask (lowest price sellers will accept)
            best_ask = float(asks[0]['price'])
            ask_size = float(asks[0]['size'])

            spread = best_ask - best_bid

            snapshot = OrderbookSnapshot(
                token_id=token_id,
                best_bid=best_bid,
                best_ask=best_ask,
                bid_size=bid_size,
                ask_size=ask_size,
                spread=spread,
                timestamp=time.time()
            )

            return snapshot

        except Exception as e:
            logger.error(f"❌ Error getting orderbook: {e}")
            return None

    def get_token_for_direction(self, market: Market, direction: str) -> Optional[str]:
        """
        Get the token_id for the given direction (UP or DOWN)

        For "Will BTC close higher?" markets:
        - UP = YES token
        - DOWN = NO token
        """
        if not market or not market.tokens:
            return None

        # Find YES token (corresponds to UP)
        for token in market.tokens:
            outcome = token.get('outcome', '').upper()

            if direction == "UP" and outcome == "YES":
                return token.get('token_id')
            elif direction == "DOWN" and outcome == "NO":
                return token.get('token_id')

        logger.warning(f"⚠️ Could not find token for direction {direction}")
        return None

    def get_market_odds(self, market: Market, direction: str, websocket_client=None) -> Optional[float]:
        """
        Get current market odds (price) for a direction
        Uses WebSocket data if available for fastest execution, falls back to REST API

        Returns the ASK price (what you'd pay to buy)
        """
        token_id = self.get_token_for_direction(market, direction)
        if not token_id:
            return None

        # Try WebSocket first for fastest execution
        if websocket_client:
            ws_orderbook = websocket_client.get_orderbook(token_id)
            if ws_orderbook and ws_orderbook.best_ask > 0:
                return ws_orderbook.best_ask

        # Fallback to REST API
        orderbook = self.get_orderbook(token_id)
        if not orderbook:
            return None

        # Return the ask price (what we'd pay to buy)
        return orderbook.best_ask
