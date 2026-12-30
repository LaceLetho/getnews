# Debug notes

## Local macOS: route outbound requests through the system proxy

Yahoo hourly (`query1.finance.yahoo.com`) and Binance USD-M (`fapi.binance.com`) clients in `crypto_news_analyzer/market_data/` call `requests.Session().get()`. They do not set a proxy in code. A default session reads `HTTP_PROXY` and `HTTPS_PROXY` from the process environment (`trust_env` is on).

When testing locally on macOS, if direct outbound requests fail, consider routing them through the system proxy.

On one local smoke test, direct Yahoo chart requests returned HTTP 403 and Binance connections were reset. The same requests succeeded after `HTTP_PROXY` and `HTTPS_PROXY` pointed at the local proxy.

1. Read the current system proxy:

```bash
scutil --proxy
```

Use `HTTPEnable` / `HTTPProxy` / `HTTPPort` and the HTTPS equivalents. If only SOCKS is enabled, use the SOCKS host and port.

2. Export the proxy for the current shell. Replace the host and port with the values from `scutil --proxy`. `7890` below is only an example:

```bash
export HTTP_PROXY=http://127.0.0.1:7890
export HTTPS_PROXY=http://127.0.0.1:7890
```

Then rerun the local fetch or analysis command in that same shell.
