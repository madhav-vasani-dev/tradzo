"""Central configuration loaded from environment (.env)."""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # Server
    host: str = "0.0.0.0"
    port: int = 8000
    cors_origins: str = "http://localhost:4200"
    frontend_base_url: str = "http://localhost:4200"

    # Upstox OAuth — bring-your-own-key (BYOK).
    # Each user registers their own Upstox app whose redirect URI must equal
    # `upstox_redirect_uri` below; they supply their own key/secret at connect
    # time. The *_client_id/secret here are an optional platform-wide fallback.
    upstox_client_id: str = ""
    upstox_client_secret: str = ""
    upstox_redirect_uri: str = "http://localhost:8000/broker/upstox/callback"

    # Jainam — Symphony XTS Retail API.
    # `jtrade.jainam.in:5000` is Jainam's XTS Retail host; override per environment.
    jainam_xts_base_url: str = "https://jtrade.jainam.in:5000"
    # XTS login "source": WebAPI for retail, WEBAPI/DEALERAPI variants exist.
    jainam_xts_source: str = "WebAPI"

    # Kotak Neo — Neo Trade API (TOTP + MPIN). Login always goes to this host; every other
    # call goes to the per-account `baseUrl` Kotak returns at login.
    kotak_login_base_url: str = "https://mis.kotaksecurities.com"
    kotak_http_timeout_seconds: float = 15.0
    # Daily automatic login for every connected Kotak account (IST, Mon–Fri), so sessions are
    # fresh well before the first entry. Accounts are also re-logged lazily when needed.
    kotak_daily_login_time: str = "08:45"
    # Optional: the server's public IP the clients whitelist on the Neo API dashboard. When set,
    # a mismatch with the IP Kotak reports at login is flagged on the account.
    kotak_expected_static_ip: str = ""
    # The server's default public IP (used by everyone without a dedicated IP from the IP pool).
    # Detected automatically when empty.
    server_public_ip: str = ""

    # Delta Exchange — Indian endpoint (broker kept for future crypto strategies).
    delta_exchange_base_url: str = "https://api.india.delta.exchange/v2"
    # USD → INR conversion rate used for crypto PnL display.
    usd_to_inr_rate: float = 85.0

    # Firebase
    firebase_credentials_path: str = "./firebase-service-account.json"

    # Token encryption
    token_encryption_key: str = ""

    # Upstox Analytics tokens are NOT used for market data (19 Dec 2026: rejected for live data).
    # Prices come from Kotak first, then a logged-in Upstox account. Set true to bring them back.
    market_data_use_analytics_token: bool = False

    # Scheduler
    enable_scheduler: bool = True
    # Seconds before the strategy entry time that the pre-stage job runs. Everything
    # slow (Firestore reads, token decryption, instrument resolution, market data) is
    # done during this window so the SELL orders can fire exactly at the entry second.
    entry_prestage_lead_seconds: int = 15
    # How long before T0 the market snapshot is taken. Must be < entry_prestage_lead_seconds,
    # and large enough to cover the option-chain fetch plus any broker instrument lookups.
    entry_marketdata_lead_seconds: int = 6
    # The strike chosen at the snapshot above can be several seconds stale by the time the
    # orders fire. This long before T0 the spot is read AGAIN; if it now rounds to a
    # different ATM strike, the strike (and broker keys) are switched before firing.
    entry_spot_refresh_lead_seconds: float = 0.6
    # Max wait for that re-read; slower → keep the strike already chosen (never delays orders).
    entry_spot_refresh_timeout: float = 0.5

    # Orders
    # Product code for equity/F&O legs. "delivery" = Upstox "D" / Jainam "NRML" (carry
    # forward, no broker auto-square-off at 15:15). "intraday" = Upstox "I" / Jainam "MIS".
    equity_product: str = "delivery"
    # NSE discontinued SL-M in the F&O segment, so brokers silently downgrade an SL-M to
    # a stop-LIMIT priced at the trigger — which does not fill through a gap. When that
    # happens we repair the order to a stop-limit whose limit price sits this far past the
    # trigger, so it still fills on a spike with a bounded worst price.
    sl_limit_buffer_pct: float = 10.0
    # How entry/exit "market" orders are sent. "market" = plain MARKET order (what has
    # worked on this account). "limit" = IOC limit priced past the LTP — switch to this if
    # a broker starts refusing API market orders (Upstox announced that from 1 Oct 2025).
    # Either way the fill is verified and an unfilled order is retried, never assumed.
    order_style: str = "market"
    # "limit" style only: first attempt sits this far past the LTP; each retry doubles it
    # (and refreshes the LTP) up to the max.
    market_protection_pct: float = 2.0
    market_protection_max_pct: float = 10.0
    order_max_attempts: int = 4
    # How long to wait for a broker to report an order's terminal state.
    order_status_timeout_seconds: float = 3.0

    # MCX Crude Oil Mini (CRUDEOILM) straddle.
    # Master switch for NEW crude entries. Set CRUDE_TRADING_ENABLED=false to stop all crude
    # entries (e.g. while brokers have MCX API orders disabled). Exits still run, so any leg
    # that is already open is still closed at the exit time.
    crude_trading_enabled: bool = True
    crude_entry_time: str = "15:29:59"
    # Exit time follows MCX's seasonal close (it moves with US daylight saving):
    #   US summer time (MCX closes 23:30) → exit at crude_exit_time_summer
    #   US winter time (MCX closes 23:55) → exit at crude_exit_time_winter
    crude_exit_time_summer: str = "23:24:59"
    crude_exit_time_winter: str = "23:49:59"
    # No crude entry on a CRUDEOILM options expiry day.
    crude_skip_option_expiry_day: bool = True
    # MCX only accepts DAY validity (no IOC), so a protected limit order rests for this long
    # before it is cancelled and re-priced.
    mcx_order_wait_seconds: float = 4.0
    upstox_mcx_instruments_url: str = (
        "https://assets.upstox.com/market-quote/instruments/exchange/MCX.json.gz"
    )

    # VWAP Intraday (5 NSE stocks, MIS). Master switch for NEW entries — exits and the 14:59:59
    # square-off always run, so anything open is still managed.
    vwap_trading_enabled: bool = True
    # Second of the minute at which prices are read and orders sent (the job stages at :57).
    vwap_check_second: float = 59.0
    upstox_nse_instruments_url: str = (
        "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"
    )

    # Crude 12.26 — CRUDEOILM futures, 12/26 EMA cross on 15-minute candles (1 lot per 1x).
    # Master switch for NEW entries; the broker stop-losses, EMA-cross exits and the EOD exit
    # always run, so anything open is still managed.
    crude_ema_trading_enabled: bool = True
    # Second of each candle's last minute at which prices are read and orders sent (stage at :57).
    crude_ema_check_second: float = 59.0
    # EOD exit (HH:MM:SS): US summer time (MCX closes 23:30) / US winter time (MCX closes 23:55,
    # exit on the 23:30 candle close).
    crude_ema_exit_time_summer: str = "23:24:00"
    crude_ema_exit_time_winter: str = "23:29:59"
    # The 40-point stop is a stop-LIMIT; its limit sits this far past the trigger (≈75 points with
    # crude near ₹7,500) so it fills through a fast move without leaving MCX's price band.
    crude_ema_sl_limit_buffer_pct: float = 1.0

    # Live market data feed (websocket) — drives live mark-to-market P&L on open positions.
    enable_live_feed: bool = True
    # How often the in-memory LTP cache is flushed to Firestore position docs.
    live_pnl_write_interval_seconds: float = 15.0   # each write is also a read for every open dashboard

    # Google Drive — used by seasonality analysis to store/retrieve 1-min OHLCV CSVs.
    # Share the Drive folder with the service-account email for write access.
    gdrive_service_account_path: str = "./gdrive-service-account.json"
    gdrive_folder_id: str = ""  # Drive folder ID (from the folder's URL)
    google_api_key: str = ""  # Optional Google API Key for Drive API v3 bulk folder pagination

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    """Cached settings singleton."""
    return Settings()


settings = get_settings()

# Indian market timezone — used by the scheduler and expiry calculations.
IST = "Asia/Kolkata"
