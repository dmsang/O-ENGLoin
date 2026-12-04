"""awing/network.py — HTTP session, captive portal login, ping, speedtest, local IP."""
import re, socket, subprocess, time
from urllib.parse import parse_qs, urljoin, urlparse

import requests
import speedtest as _speedtest_lib
from bs4 import BeautifulSoup

from .compat import IS_WIN, NO_WIN
from .state  import _add_log, _last_login_time, _update_session_remaining

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
_BROWSER_HEADERS = {"User-Agent": _BROWSER_UA}

_CAPTIVE_FIELD_MAP = (
    ("serial", ("serial",)),
    ("client_mac", ("client_mac", "client-mac", "mac")),
    ("client_ip", ("client_ip", "client-ip", "ip")),
    ("userurl", ("userurl", "dst", "link-orig")),
    ("login_url", ("login_url", "login-url", "link-login-only")),
    ("chap_id", ("chap-id", "chap_id")),
    ("chap_challenge", ("chap-challenge", "chap_challenge")),
)

def dbg(msg):
    from awing import _debug_on
    if _debug_on[0]: _add_log("DBG", msg)

# ── Session ───────────────────────────────────────────────────────────────────
def create_session():
    s = requests.Session()
    s.headers.update(_BROWSER_HEADERS)
    return s

# ── Connectivity check ────────────────────────────────────────────────────────
def has_internet(settings, timeout=None):
    url = settings["check_url"]
    tmo = timeout if timeout is not None else min(settings.get("request_timeout", 10), 2.5)
    try:
        r = requests.get(url, headers=_BROWSER_HEADERS, timeout=tmo, allow_redirects=False)
        return r.status_code == 204
    except Exception: return False


# ── Gateway Status & Remaining Time ───────────────────────────────────────────
def _parse_duration(s):
    total = 0
    h = re.search(r"(\d+)\s*(?:h|hr|giờ)", s, re.I)
    if h: total += int(h.group(1)) * 3600
    m = re.search(r"(\d+)\s*(?:m|min|phút)", s, re.I)
    if m: total += int(m.group(1)) * 60
    sec = re.search(r"(\d+)\s*(?:s|sec|giây)", s, re.I)
    if sec: total += int(sec.group(1))
    return total

def get_gateway_status(settings, timeout=2.0):
    gw = settings.get("gateway", "192.168.200.1")
    try:
        r = requests.get(f"http://{gw}/status", headers=_BROWSER_HEADERS, timeout=timeout)
        text = r.content.decode("utf-8", errors="ignore")
        soup = BeautifulSoup(text, "html.parser")
        info = {}
        for tr in soup.select("table tr"):
            tds = tr.find_all("td")
            if len(tds) == 2:
                k = tds[0].get_text(strip=True).lower()
                v = tds[1].get_text(strip=True)
                if "ip" in k: info["ip"] = v
                elif "mac" in k: info["mac"] = v
                elif any(x in k for x in ["còn lại", "remaining", "left", "time left"]):
                    info["remaining_str"] = v
                    info["remaining_sec"] = _parse_duration(v)
                elif any(x in k for x in ["kết nối", "connected", "uptime"]):
                    info["uptime_str"] = v
                    info["uptime_sec"] = _parse_duration(v)
        return info
    except Exception:
        return {}

def get_session_remaining(settings, timeout=2.0):
    st = get_gateway_status(settings, timeout=timeout)
    return st.get("remaining_sec")

# ── Captive portal ────────────────────────────────────────────────────────────
def _is_status_url(url):
    path = urlparse(url).path.lower()
    return any(path.endswith(p) for p in ("/status", "/status.html", "/alogin", "/alogin.html"))

def _is_status_or_logged_in(url, soup, html):
    if soup.select_one("#authForm"):
        return False
    if _is_status_url(url):
        return True
    if soup.select_one('form[name="logout"], form[action*="logout"]'):
        return True
    low = html.lower()
    return ("bạn đã đăng nhập" in low or "already logged in" in low or "you are logged in" in low)

def _extract_redirect_url(base_url, soup, html):
    """Find redirect target from <meta http-equiv='refresh'> or inline JS."""
    meta = soup.find("meta", attrs={"http-equiv": re.compile(r"refresh", re.I)})
    if meta and meta.get("content"):
        m = re.search(r"url\s*=\s*['\"]?([^'\"\s;>]+)", meta["content"], re.I)
        if m:
            return urljoin(base_url, m.group(1))
    for pat in (
        r"(?:window\.)?location(?:\.href)?\s*=\s*unescape\(\s*['\"]([^'\"]+)['\"]\s*\)",
        r"(?:window\.)?location(?:\.href)?\s*=\s*['\"]([^'\"]+)['\"]",
        r"(?:window\.)?location\.replace\(\s*['\"]([^'\"]+)['\"]\s*\)",
    ):
        m = re.search(pat, html, re.I)
        if m:
            return urljoin(base_url, m.group(1))
    return None

def _is_awing_url(url, awing_login_url):
    host = urlparse(url).netloc.lower()
    cfg_host = urlparse(awing_login_url).netloc.lower()
    return bool(host and ("awing" in host or (cfg_host and host == cfg_host)))

def _has_captive_query(url):
    qs = parse_qs(urlparse(url).query, keep_blank_values=True)
    keys = {k.lower() for k in qs}
    return bool(keys & {"client_mac", "chap-id", "chap_id", "chap-challenge", "chap_challenge", "serial", "login_url"})

def _extract_captive_from_url(url):
    qs = parse_qs(urlparse(url).query, keep_blank_values=True)
    params = {}
    for k, vals in qs.items():
        params[k] = vals[0] if vals else ""
    for norm_k, aliases in _CAPTIVE_FIELD_MAP:
        for alias in aliases:
            for qk, qv in params.items():
                if qk.lower() == alias and norm_k not in params:
                    params[norm_k] = qv
                    break
    params["_direct_awing_url"] = url
    return params

def _find_auth_form(soup, awing_login_url):
    """Locate the captive redirect form (#authForm or equivalent fallback)."""
    form = soup.select_one("#authForm")
    if form:
        return form
    captive_keys = {
        "client_mac", "client_ip", "login_url",
        "chap-id", "chap_id", "chap-challenge", "chap_challenge", "serial",
    }
    candidates = [
        f for f in soup.find_all("form")
        if (f.get("name") or "").lower() != "logout"
        and "logout" not in (f.get("action") or "").lower()
    ]
    for f in candidates:
        action = (f.get("action") or "").lower()
        if _is_awing_url(action, awing_login_url) or "awing" in action:
            return f
    for f in candidates:
        inp_keys = {
            attr.lower()
            for el in f.find_all("input")
            for attr in (el.get("id"), el.get("name"))
            if attr
        }
        if len(inp_keys & captive_keys) >= 2:
            return f
    return None

def _extract_captive_from_form(form, page_url):
    """Extract captive portal inputs from a BeautifulSoup <form>."""
    by_key = {}
    extra = {}
    for el in form.find_all("input"):
        if (el.get("type") or "").lower() in ("submit", "button", "reset", "image"):
            continue
        val = el.get("value", "")
        el_id = el.get("id")
        el_name = el.get("name")
        if el_id:
            by_key[el_id.lower()] = val
        if el_name:
            by_key.setdefault(el_name.lower(), val)
            extra[el_name] = val

    params = {}
    matched = 0
    for norm_k, aliases in _CAPTIVE_FIELD_MAP:
        for alias in aliases:
            if alias in by_key:
                params[norm_k] = by_key[alias]
                matched += 1
                break
    for k, v in extra.items():
        if k not in params and k.replace("-", "_") not in params:
            params[k] = v

    if form.get("id") == "authForm" and matched == 0:
        raise RuntimeError("Found #authForm but no captive input fields inside")
    if matched == 0 and "awing" not in (form.get("action") or "").lower():
        return None, None

    action = urljoin(page_url, form["action"]) if form.get("action") else None
    return params, action

def _describe_response(resp, soup, html):
    title = soup.title.get_text(strip=True) if soup and soup.title else ""
    forms = []
    if soup:
        for f in soup.find_all("form")[:3]:
            forms.append(f"id={f.get('id') or '-'} name={f.get('name') or '-'} action={f.get('action') or '-'}")
    redir = _extract_redirect_url(resp.url, soup, html) if soup else None
    parts = [f"HTTP {resp.status_code}", f"url={resp.url}"]
    if title: parts.append(f"title={title!r}")
    if forms: parts.append("forms=[" + "; ".join(forms) + "]")
    if redir: parts.append(f"redir={redir}")
    return ", ".join(parts)

def _classify_redirect_target(target_url, awing_login_url):
    """Classify a redirect URL as already-online (/status) or AWING target with query params."""
    if _is_status_url(target_url):
        return {"_already_online": True}
    if _is_awing_url(target_url, awing_login_url) or _has_captive_query(target_url):
        return _extract_captive_from_url(target_url)
    return None

def _inspect_captive_url(session, start_url, awing_login_url, timeout):
    """Follow gateway redirects up to 4 hops to locate captive form, AWING URL, or /status."""
    cur_url = start_url
    last_info = None
    for _ in range(4):
        r = session.get(cur_url, timeout=timeout, allow_redirects=False)
        if r.status_code == 204:
            return {"_already_online": True}, r.url, None
        if 300 <= r.status_code < 400 and "Location" in r.headers:
            loc = urljoin(cur_url, r.headers["Location"])
            classified = _classify_redirect_target(loc, awing_login_url)
            if classified is not None:
                return classified, loc, None
            cur_url = loc
            continue

        r.raise_for_status()
        html = r.content.decode("utf-8", errors="replace")
        soup = BeautifulSoup(html, "html.parser")
        last_info = (r, soup, html)

        if _is_status_or_logged_in(r.url, soup, html):
            return {"_already_online": True}, r.url, last_info

        form = _find_auth_form(soup, awing_login_url)
        if form:
            params, action = _extract_captive_from_form(form, r.url)
            if params is not None:
                if action:
                    params["_form_action"] = action
                return params, r.url, last_info

        redir = _extract_redirect_url(r.url, soup, html)
        if redir:
            classified = _classify_redirect_target(redir, awing_login_url)
            if classified is not None:
                return classified, redir, last_info
            if redir != cur_url:
                cur_url = redir
                continue
        break
    return None, cur_url, last_info

def get_captive_info(session, settings, timeout=None):
    gw = settings["gateway"]
    tmo = timeout if timeout is not None else min(settings.get("request_timeout", 10), 2.0)
    awing_url = settings["awing_login_url"]

    probes = [f"http://{gw}/login", f"http://{gw}/"]
    first_info = None
    for probe in probes:
        try:
            params, res_url, info = _inspect_captive_url(session, probe, awing_url, tmo)
            if first_info is None and info is not None:
                first_info = info
            if params is not None:
                return params, res_url
        except requests.RequestException:
            if probe == probes[0] and first_info is None:
                raise

    check_url = settings.get("check_url")
    if check_url:
        try:
            params, res_url, info = _inspect_captive_url(session, check_url, awing_url, tmo)
            if first_info is None and info is not None:
                first_info = info
            if params is not None:
                return params, res_url
        except requests.RequestException:
            pass

    if first_info is not None:
        resp, soup, html = first_info
        desc = _describe_response(resp, soup, html)
        snippet = re.sub(r"\s+", " ", html).strip()[:220]
        dbg(f"Captive probe failed: {desc} | body={snippet}")
        raise RuntimeError(f"Cannot find #authForm in captive response ({desc})")
    raise RuntimeError("Cannot find #authForm in captive response")

def do_login(settings, log_cb, max_retries=3):
    gw = settings.get("gateway", "192.168.200.1")
    if not gw:
        log_cb("ERR", "No default gateway configured")
        return False

    req_tmo = settings.get("request_timeout", 10)
    gw_tmo  = min(req_tmo, 2.0)
    wan_tmo = min(req_tmo, 3.0)

    for attempt in range(1, max_retries + 1):
        session = create_session()
        try:
            if attempt == 1:
                log_cb("INFO", f"Connecting to gateway {gw}...")
            else:
                log_cb("INFO", f"Connecting to gateway {gw} (attempt {attempt}/{max_retries})...")

            captive, _ = get_captive_info(session, settings, timeout=gw_tmo)
            if captive.get("_already_online"):
                if has_internet(settings, timeout=1.5):
                    _last_login_time[0] = time.time()
                    rem = get_session_remaining(settings, timeout=1.5)
                    if rem is not None:
                        _update_session_remaining(rem)
                    log_cb("OK", "Already online! Session active")
                    return True
                raise RuntimeError("Gateway redirected to status, but internet check failed")

            direct_awing_url = captive.pop("_direct_awing_url", None)
            form_action = captive.pop("_form_action", None)
            log_cb("INFO", f"MAC:{captive.get('client_mac', '?')} IP:{captive.get('client_ip', '?')}")

            target_awing = settings["awing_login_url"]
            if form_action and "awing" in form_action.lower():
                target_awing = form_action

            if direct_awing_url:
                r = session.get(direct_awing_url, timeout=wan_tmo)
            else:
                r = session.get(target_awing, params=captive, timeout=wan_tmo)
            r.raise_for_status()
            awing_url = r.url

            parsed_awing = urlparse(awing_url)
            if parsed_awing.scheme and "awing" in parsed_awing.netloc.lower():
                verify = f"{parsed_awing.scheme}://{parsed_awing.netloc}/Home/VerifyUrl"
            else:
                verify = target_awing.split("?", 1)[0].replace("/login", "/Home/VerifyUrl")

            r = session.post(verify,
                headers={"X-Requested-With": "XMLHttpRequest", "Referer": awing_url},
                timeout=wan_tmo)
            r.raise_for_status()

            data = r.json()
            ctx = data["captiveContext"]
            campaign = ctx["campaignData"]
            log_cb("INFO", "Session:" + str(campaign["sessionId"])[:12] + "...")

            auth = ctx.get("contentAuthenForm")
            if not auth:
                raise RuntimeError("No contentAuthenForm in response")
            soup = BeautifulSoup(auth, "html.parser")
            form = soup.select_one("#frmLogin")
            if not form:
                raise RuntimeError("Cannot find #frmLogin")
            action = form.get("action")
            if not action:
                raise RuntimeError("Form has no action")
            action = urljoin(awing_url, action)
            fd = {el.get("name"): el.get("value", "") for el in form.select("input") if el.get("name")}
            log_cb("INFO", "Logging in as: " + str(fd.get("username", "?")))

            r2 = session.post(action, data=fd,
                headers={"Referer": awing_url}, allow_redirects=True, timeout=wan_tmo)

            log_cb("INFO", "Verifying connection...")
            for _ in range(5):
                if has_internet(settings, timeout=1.2):
                    _last_login_time[0] = time.time()
                    rem = get_session_remaining(settings, timeout=1.5)
                    if rem is not None:
                        _update_session_remaining(rem)
                    log_cb("OK", "Login successful! Internet OK")
                    return True
                time.sleep(0.2)

            if attempt < max_retries:
                log_cb("WARN", f"Internet not yet active — retrying immediately ({attempt+1}/{max_retries})...")
                time.sleep(0.1)
                continue
            else:
                log_cb("WARN", "Login done but internet not yet active")
                return False

        except requests.RequestException as e:
            err_msg = str(e)
            if attempt < max_retries:
                log_cb("WARN", f"Network error: {err_msg} — retrying immediately ({attempt+1}/{max_retries})...")
                time.sleep(0.1)
                continue
            else:
                log_cb("ERR", f"Network error: {err_msg}")
                return False
        except Exception as e:
            err_msg = str(e)
            if attempt < max_retries:
                log_cb("WARN", f"Error: {err_msg} — retrying immediately ({attempt+1}/{max_retries})...")
                time.sleep(0.1)
                continue
            else:
                log_cb("ERR", f"Error: {err_msg}")
                return False

    return False

# ── Local IP ──────────────────────────────────────────────────────────────────
def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.5); s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]; s.close(); return ip
    except Exception: pass
    try:
        host = socket.gethostname(); ip = socket.gethostbyname(host)
        if ip and not ip.startswith("127."): return ip
    except Exception: pass
    return "N/A"

# ── Ping ──────────────────────────────────────────────────────────────────────
def ping_host(host="8.8.8.8", count=3):
    try:
        result = subprocess.run(
            ["ping", ("-n" if IS_WIN else "-c"), str(count), host],
            capture_output=True, encoding="utf-8", errors="ignore",
            timeout=6, **NO_WIN)
        out = result.stdout
        times = [int(m) for m in re.findall(r"time[=<](\d+)ms", out, re.IGNORECASE)]
        loss_m = re.search(r"\((\d+)%", out)
        avg_ms = (sum(times) // len(times)) if times else None
        loss_pct = int(loss_m.group(1)) if loss_m else (0 if times else 100)
        return avg_ms, loss_pct
    except Exception: return None, None

# ── Speedtest ─────────────────────────────────────────────────────────────────
def run_speedtest_threaded(result_holder, stop_ev):
    res = result_holder[0] if isinstance(result_holder, (list, tuple)) else result_holder
    try:
        st = _speedtest_lib.Speedtest(secure=True)
        st._shutdown_event = stop_ev
        if stop_ev.is_set(): return

        res["phase"] = "Finding best server..."
        st.get_best_server()
        if stop_ev.is_set(): return

        srv = st.results.server; client = st.config.get("client",{})
        sponsor = srv.get("sponsor","").strip(); name = srv.get("name","").strip()
        server_str = f"{sponsor} - {name}" if sponsor and name else (sponsor or name or "Unknown")
        lat = srv.get("latency")
        if lat is not None: server_str += f" ({lat:.1f}ms)"
        res["server"] = server_str
        pub_ip = client.get("ip",""); isp = client.get("isp","")
        if pub_ip:
            res["public_ip"] = f"{pub_ip} ({isp})" if isp else pub_ip

        res["phase"] = "Testing download..."
        dl_count = [0]
        def dl_cb(i, total, start=False, end=False):
            if end:
                dl_count[0] += 1
                res["dl_pct"] = min(100, int((dl_count[0]/max(1,total))*100))
        dl = st.download(callback=dl_cb) / 1_000_000
        res["download"] = dl; res["dl_pct"] = 100
        if stop_ev.is_set(): return

        res["phase"] = "Testing upload..."
        ul_count = [0]
        def ul_cb(i, total, start=False, end=False):
            if end:
                ul_count[0] += 1
                res["ul_pct"] = min(100, int((ul_count[0]/max(1,total))*100))
        ul = st.upload(callback=ul_cb) / 1_000_000
        res["upload"] = ul; res["ul_pct"] = 100
        if stop_ev.is_set(): return
        res["phase"] = "done"
    except Exception as e:
        if not stop_ev.is_set():
            err_msg = str(e)
            if "No matched servers" in err_msg or "Cannot retrieve speedtest configuration" in err_msg:
                err_msg = "Cannot reach Speedtest servers"
            res["phase"] = "error"; res["error"] = err_msg