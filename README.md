# Kiwoom Flask Dashboard

Flask dashboard for:

- Daily chart view
- Name or symbol search
- Timeframe switch from `1m` to `1w`
- Resistance line
- Volume profile
- Trend line
- Price channel
- Fibonacci levels
- R/R ratio
- RSI
- Stock percent change
- MACD sub-chart with signal lines
- Trade planner table with `classification`, `진입가`, `손절가`, `익절가`, `date`, `result`
- Order buttons to send buy / stop / take-profit instructions to Kiwoom

## Setup

```bash
cd /Users/jh-5/kiwoom_dashboard
cp .env.example .env.local.sh
source .env.local.sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Open `http://127.0.0.1:5000`.

## Environment variables

```bash
export KIWOOM_APP_KEY="your_app_key"
export KIWOOM_APP_SECRET="your_app_secret"
export KIWOOM_USE_SIMULATION="false"
export KIWOOM_DEFAULT_SYMBOL="005930"
export KIWOOM_DEFAULT_EXCHANGE="KRX"
export FLASK_SECRET_KEY="change-me"
```

The app reads `KIWOOM_APP_SECRET` or `KIWOOM_SECRET_KEY`. If the credentials are missing, it runs in sample-data mode so the UI can still be used.

## Notes

- Chart requests use Kiwoom `ka10081` on `/api/dostk/chart`.
- Minute chart requests are wired to `ka10080` and weekly chart requests to `ka10082`.
- Stock info lookup uses `ka10001` on `/api/dostk/stkinfo`.
- Buy / sell orders use `/api/dostk/ordr` with `kt10000` and `kt10001`.
- 손절 is sent as a sell order using the configured stop order type. Default is `28` (`스톱지정가`) based on the Kiwoom REST order guide.
- 익절 sends a sell order for roughly 90% of the position, leaving the configured remainder on the book.
- To reduce UI confusion, order-type fields are no longer exposed in the form. The app uses internal default codes when sending buy / stop / take orders.

## Important limitation

This app can submit stop/take-profit orders into Kiwoom, but exact exchange-side behavior still depends on the order type codes and what Kiwoom supports for your account, market, and server mode. Test with the mock environment before using live orders.
