# social-media-analysis

Fetches the latest posts of a Sina Weibo user (default **[@wu2198 — weibo.com/u/1216826604](https://weibo.com/u/1216826604)**),
keeps everything published in the **last 24 hours**, summarizes the **stock-related**
content, and pushes the digest to a **Feishu (Lark) custom-bot webhook**.

Built to run **once a day at 09:00**, so each run covers *yesterday 9am → today 9am*.

Pure Python standard library — **no `pip install` required**.

---

## 1. Quick start

```powershell
cd D:\pp\social-media-analysis

# 1. sanity check (offline unit tests)
python weibo_feishu_digest.py --self-test

# 2. verify Feishu delivery  -> a test card lands in your chat
python weibo_feishu_digest.py --test-feishu

# 3. REQUIRED: give it a Weibo login cookie (see §2)
python weibo_feishu_digest.py --set-cookie

# 3b. RECOMMENDED: make the cookie maintain itself, so you never repaste it
pip install playwright
python -m playwright install chromium
python weibo_feishu_digest.py --login

# 4. verify configuration + Weibo access
python weibo_feishu_digest.py --check

# 5. see what would be sent, without sending it
python weibo_feishu_digest.py --dry-run

# 6. real run -> posts to Feishu
python weibo_feishu_digest.py

# 7. schedule it every day at 09:00
powershell -NoProfile -ExecutionPolicy Bypass -File .\install_schedule.ps1
```

Requires **Python 3.8+** on `PATH`. The core script is **standard library only**;
Playwright is optional and used solely for automatic cookie renewal.

---

## 2. The Weibo cookie is mandatory

Weibo **no longer serves user timelines to anonymous callers** — both
`m.weibo.cn/api/container/getIndex` and `weibo.com/ajax/statuses/mymblog` now
redirect to `passport.weibo.com` (`ok:-100` / `403`). A guest/visitor token is
not enough; only a real logged-in session works.

The easiest way to supply one:

```powershell
python weibo_feishu_digest.py --set-cookie
```

It prints the instructions, reads the pasted cookie, **validates it against both
Weibo APIs**, and only then writes `WEIBO_COOKIE=` into `.env` (git-ignored).

To get the cookie:

1. Log in at <https://weibo.com/u/1216826604> in your browser.
2. Press **F12** → **Network** → refresh the page.
3. Click any request to `weibo.com` → **Request Headers** → copy the whole
   `Cookie:` value.
4. Paste it when `--set-cookie` asks for it.

The cookie usually stays valid for weeks. Its exact expiry is decoded from the
`ALF` field and shown by `--check`:

```
Cookie 有效期: Cookie 有效期至 2026-09-03 15:58（剩余 30.0 天）
```

### Never paste a cookie again (recommended)

Pasting a fresh cookie every month is a chore, so the tool can maintain it
itself. It drives **its own browser profile** (`browser_profile/`, git-ignored)
via Playwright — you authenticate once, and every later run reuses and renews
that session headlessly.

```powershell
pip install playwright
python -m playwright install chromium
python weibo_feishu_digest.py --login
```

`--login` is smart about the starting point:

- **A working `WEIBO_COOKIE` already in `.env`** → it seeds the profile from
  that cookie silently, verifies the session survives a browser restart, and
  finishes without opening a window. No QR code, no typing.
- **No cookie, or the session is dead** → it opens a real browser window; scan
  the QR code with the Weibo app, and it closes itself once you are in.

From then on every run calls `maintain_cookie()` before fetching:

| Situation | Behaviour |
| --- | --- |
| `COOKIE_REFRESH_EVERY_RUN=true` *(recommended)* | visits Weibo headlessly on every daily run and saves the renewed cookie |
| `COOKIE_REFRESH_EVERY_RUN=false` and more than `COOKIE_REFRESH_DAYS` (10) left | nothing happens |
| `COOKIE_REFRESH_EVERY_RUN=false` and fewer than 10 days left | headless renewal from the browser profile |
| A fetch fails anyway | one automatic refresh, then the fetch is retried once |
| Any attempted renewal needs human action | the normal Feishu report is marked `需要手动操作` and includes exact recovery commands |

Manual controls: `--refresh-cookie` forces a headless renewal now.
`--no-auto-refresh` (or `AUTO_REFRESH_COOKIE=false`) disables browser renewal,
but the Feishu reminder remains active. Once the cookie has `COOKIE_WARN_DAYS`
(default 5) or less remaining, each daily report includes the required manual
steps until the cookie is replaced.

> **Why not read the cookie out of Edge/Chrome?** Modern browsers encrypt their
> cookie stores (App-Bound Encryption) precisely to stop other processes reading
> them. That protection is worth respecting, so the tool logs in to a profile it
> owns instead of prying into yours.

Playwright is entirely optional — without it the script still runs, it just
falls back to the manual `--set-cookie` flow and the expiry warnings.

### Two backends

| `WEIBO_BACKEND` | API | Matching cookie |
| --- | --- | --- |
| `auto` *(default)* | picks the one matching your cookie, falls back to the other | either |
| `mobile` | `m.weibo.cn/api/container/getIndex` | `_T_WM`, `MLOGIN`, … |
| `pc` | `weibo.com/ajax/statuses/mymblog` | `XSRF-TOKEN`, `WBPSESS`, … |

---

## 3. Configuration

All settings live in `.env` (git-ignored). `.env.example` documents every key.

`.env` is already created with your Feishu webhook:

```
FEISHU_WEBHOOK_URL=https://open.feishu.cn/open-apis/bot/v2/hook/<your-hook-id>
WEIBO_UID=1216826604
WEIBO_SCREEN_NAME=wu2198
DIGEST_HOURS=24
```

### Feishu bot security setting

| Bot security mode | What to do |
| --- | --- |
| 自定义关键词 (keyword) | Make sure the keyword appears in the title. The default title contains `微博`, `股市`, `摘要`. |
| 签名校验 (signature) | Put the secret in `FEISHU_WEBHOOK_SECRET=`. |
| IP 白名单 | Whitelist the machine's public IP. |

### Weibo cookie

See **§2** — this is required, and `--set-cookie` is the easiest way to set it.

For scheduled runs, a persistent Windows `WEIBO_COOKIE` environment variable
takes precedence over the value in `.env`. `run_daily.ps1` reloads the current
User-level value (then Machine-level value) every time it starts, so replacing
the cookie in Windows takes effect on the next daily run without reinstalling
the task or restarting Task Scheduler. A persistent environment value is only a
static starting cookie; it does not rotate itself. With
`COOKIE_REFRESH_EVERY_RUN=true`, the dedicated browser profile replaces that
value in memory before each fetch and stores the renewed cookie in `.env`. The
cookie value is never written to the log.

### Summarization engine

| `SUMMARIZER` | Behaviour |
| --- | --- |
| `auto` *(default)* | Uses an LLM when `LLM_API_KEY` is set, otherwise the offline keyword summarizer. |
| `llm` | Forces the LLM; automatically falls back to keywords if the API call fails. |
| `heuristic` | Never calls an LLM. Extractive summary + stock-code/sector/sentiment extraction. |
| `none` | Same as `heuristic`. |

Any **OpenAI-compatible** endpoint works — just set three keys in `.env`:

```
LLM_BASE_URL=https://api.deepseek.com/v1
LLM_API_KEY=sk-...
LLM_MODEL=deepseek-chat
```

Known-good combinations:

| Provider | `LLM_BASE_URL` | `LLM_MODEL` |
| --- | --- | --- |
| OpenAI | `https://api.openai.com/v1` | `gpt-4o-mini` |
| DeepSeek | `https://api.deepseek.com/v1` | `deepseek-chat` |
| Moonshot | `https://api.moonshot.cn/v1` | `moonshot-v1-8k` |
| 通义千问 | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus` |
| Ollama (local) | `http://localhost:11434/v1` | `qwen2.5:7b` |

Without an API key everything still works — you just get the keyword-based
digest instead of a natural-language one.

---

## 4. Scheduling (daily at 09:00)

```powershell
# install
powershell -NoProfile -ExecutionPolicy Bypass -File .\install_schedule.ps1

# custom time
powershell -NoProfile -ExecutionPolicy Bypass -File .\install_schedule.ps1 -Time 12:00

# force an interactive task (only fires while you are signed in)
powershell -NoProfile -ExecutionPolicy Bypass -File .\install_schedule.ps1 -OnlyWhenLoggedOn

# run it immediately to verify
Start-ScheduledTask -TaskName WeiboStockDigest

# inspect
Get-ScheduledTask -TaskName WeiboStockDigest | Get-ScheduledTaskInfo

# remove
powershell -NoProfile -ExecutionPolicy Bypass -File .\install_schedule.ps1 -Uninstall
```

The task runs `run_daily.ps1`, which normally calls the script with `--hours 24`
and appends to `logs\digest-YYYY-MM-DD.log`. Before each run, the wrapper:

- Reloads the latest persistent Windows `WEIBO_COOKIE`.
- Reads `state.json`; if the previous successful delivery is older than 24
  hours, expands the lookback window to backfill the missed period. Existing
  post IDs are still de-duplicated.

`-StartWhenAvailable` is set, so a run missed because the machine was off fires
as soon as it comes back.

Once registered the task lives in Windows Task Scheduler — it keeps firing after
you close the terminal. Two things it still needs:

- **The PC must be powered on and awake at 09:00.** `WakeToRun` is off; a missed
  run is caught up on the next wake.
- **Logon type.** The installer first tries an `S4U` principal (fires even when
  you are signed out). Registering `S4U` requires the *Log on as a batch job*
  right — if it is denied the script automatically falls back to an
  `Interactive` principal, which only fires **while you are logged on**. Check
  which one you got with:

  ```powershell
  (Get-ScheduledTask -TaskName WeiboStockDigest).Principal.LogonType
  ```

> The lookback window is **relative to the run time**, not a fixed calendar day.
> Running at 09:00 with `--hours 24` therefore covers 09:00 yesterday → 09:00 today.
> `DEDUPE=true` additionally guarantees a post is never pushed twice, even if a
> run is late or repeated.

---

## 5. CLI reference

```
python weibo_feishu_digest.py [options]

  --uid UID                 Weibo numeric user id            (default 1216826604)
  --screen-name NAME        Name shown in the message title  (default wu2198)
  --hours N                 Look-back window in hours        (default 24)
  --max-pages N             Max timeline pages to fetch      (default 4)
  --backend {auto,mobile,pc}  Which Weibo API to use         (default auto)
  --cookie COOKIE           Raw Weibo Cookie header (overrides WEIBO_COOKIE)
  --webhook URL             Override FEISHU_WEBHOOK_URL
  --secret SECRET           Feishu signing secret
  --summarizer {auto,llm,heuristic,none}
  --no-stock-filter         Keep every post, not just stock-related ones
  --no-dedupe               Do not skip posts sent by an earlier run
  --no-card                 Send plain text instead of an interactive card
  --quiet-when-empty        Send nothing when there is no fresh post
  --state-file PATH         De-duplication state file        (default state.json)
  --dry-run                 Print the digest instead of sending it
  --check                   Verify config + Weibo access, then exit
  --set-cookie              Paste a Weibo cookie, validate it, save it to .env
  --login                   Set up self-renewing cookies (seeds from an existing
                            cookie, or opens a browser to log in once)
  --refresh-cookie          Renew the cookie headlessly from the saved profile
  --no-auto-refresh         Do not renew the cookie automatically during a run
  --test-feishu             Send a connectivity test card to Feishu, then exit
  --log-file PATH           Append logs to a file
  -v, --verbose             Debug logging
  --self-test               Run the offline unit tests and exit
```

Exit codes: `0` success · `1` config/unhandled error · `2` Weibo fetch failed
(a failure notice is also pushed to Feishu).

---

## 6. How it works

```
cookie maintenance                  ->  visit the dedicated browser profile on
        |                               every run (recommended), renew + persist
        v
m.weibo.cn/api/container/getIndex   ->  paginate until older than the cutoff
   or weibo.com/ajax/statuses/mymblog    (pinned posts ignored for the stop rule)
        |                                 auto-fallback between both backends
        v
statuses/extend | ajax/statuses/longtext
        |                           ->  expand "全文" long posts + long retweets
        v
HTML -> plain text                  ->  <br>, emoji alt text, links, entities
        |
        v
time filter (last 24h, Asia/Shanghai)
        |
        v
stock relevance filter              ->  ~150 A-share keywords, 6-digit codes,
        |                               $cashtags$, #topics#
        v
summarize                           ->  LLM (OpenAI-compatible) or offline
        |                               extractive + sentiment fallback
        v
Feishu webhook                      ->  interactive card, auto-chunked,
                                        optional HMAC-SHA256 signature
```

### Files

| File | Purpose |
| --- | --- |
| `weibo_feishu_digest.py` | The whole pipeline (single self-contained script, stdlib only). |
| `weibo_cookie_refresh.py` | Optional cookie auto-renewal (expiry decoding + Playwright profile). |
| `test_weibo_feishu_digest.py` | Offline unit tests (`python -m unittest test_weibo_feishu_digest -v`). |
| `run_daily.ps1` | Wrapper used by Task Scheduler; handles logging + UTF-8. |
| `install_schedule.ps1` | Registers/removes the 09:00 daily task. |
| `.env` / `.env.example` | Configuration (`.env` is git-ignored). |
| `state.json` | Auto-created; ids already pushed, for de-duplication. |
| `browser_profile/` | Auto-created; the automation browser's own logged-in session (git-ignored). |
| `logs/` | Auto-created daily run logs. |

---

## 7. Troubleshooting

| Symptom | Fix |
| --- | --- |
| `ok=-100` / `403` from both backends | Cookie missing or expired → `--refresh-cookie`, or `--set-cookie` if you never ran `--login`. |
| `登录状态已失效，请重新运行 --login` | The automation profile was logged out → run `--login` and scan the QR code. |
| Feishu report says `需要手动操作` | Follow the commands in that report; normal digest delivery continues when fetching can still succeed. |
| `--login` says playwright is missing | `pip install playwright && python -m playwright install chromium`. |
| Cookie keeps expiring monthly | You are still on the manual flow — run `--login` once to enable self-renewal. |
| `Feishu rejected the message (code=19024)` | Signature required — set `FEISHU_WEBHOOK_SECRET`. |
| `code=19021` / keyword error | Bot uses keyword security; keep `微博`/`股市`/`摘要` in the title. |
| Nothing is sent | Nothing new in the window, or already de-duped. Try `--no-dedupe --dry-run`. |
| Everything gets filtered out | Lower `STOCK_THRESHOLD`, or run with `--no-stock-filter`. |
| Garbled Chinese in the console | Use `run_daily.ps1`, or set `PYTHONUTF8=1`. |
| Task never fires | The task runs only when the user is logged on; check `Get-ScheduledTaskInfo`. |

---

## 8. Disclaimer

The digest is generated automatically from third-party public social-media
content. It is **not investment advice**. Weibo's mobile API is undocumented and
may change or throttle without notice.
