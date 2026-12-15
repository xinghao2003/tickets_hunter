#!/usr/bin/env python3
#encoding=utf-8
"""platforms/goliveasia.py -- Go Live Asia platform (golive-asia.com).

Purchase flow (ticketing engine hosted on golive-asia.thaiticketmajor.com):
  1. Event detail page (golive-asia.com/event-detail/{id}/{slug})
     - Click "BUY NOW" button -> redirects to thaiticketmajor
  2. Conditions page (/booking/prww/verify_condition.php)
     - Accept T&Cs checkbox, click "Buy Ticket"
  3. Zone selection (/booking/prww/zones.php)  [Step 1/4]
     - Image map with <area> elements for each section
     - Links: fixed.php#SECTION (reserved) or festival.php#SECTION (standing)
  4. Seat selection (/booking/prww/fixed.php)  [Step 2/4]
     - HTML table grid, click available seats (id="checkseat-{ROW}-{NUM}")
     - Click "Book Now" link
  5. Attendee details (/booking/prww/enroll.php)  [Step 2/4 cont.]
     - Pre-filled form, click "Proceed to Payment Page"
  6. Payment page (external 2C2P gateway)
"""

import asyncio
import json
import random
import time
import traceback
import urllib.parse

from zendriver import cdp

import util
from nodriver_common import (
    CONST_FROM_TOP_TO_BOTTOM,
    CONST_FROM_BOTTOM_TO_TOP,
    CONST_CENTER,
    CONST_RANDOM,
    check_and_handle_pause,
    evaluate_with_pause_check,
    play_sound_while_ordering,
    send_discord_notification,
    send_telegram_notification,
    sleep_with_pause_check,
)


__all__ = [
    "nodriver_goliveasia_login",
    "nodriver_goliveasia_check_login_status",
    "nodriver_goliveasia_handle_login_popup",
    "nodriver_goliveasia_event_page",
    "nodriver_goliveasia_event_page_buy_button",
    "nodriver_goliveasia_date_auto_select",
    "nodriver_goliveasia_get_sections",
    "nodriver_goliveasia_area_auto_select",
    "nodriver_goliveasia_seat_auto_select",
    "nodriver_goliveasia_assign_ticket_number",
    "nodriver_goliveasia_verify",
    "nodriver_goliveasia_order_access_code",
    "nodriver_goliveasia_ticket_agree",
    "nodriver_goliveasia_confirm_order",
    "nodriver_goliveasia_check_queue_status",
    "nodriver_goliveasia_handle_queue",
    "nodriver_goliveasia_error_handler",
    "nodriver_goliveasia_main",
]

CONST_GOLIVEASIA_TTM_DOMAIN = "golive-asia.thaiticketmajor.com"
CONST_GOLIVEASIA_LOGIN_URL = "https://www.golive-asia.com/login"
CONST_GOLIVEASIA_TTM_WAIT_DOMAIN = "wait.thaiticketmajor.com"
CONST_GOLIVEASIA_TTM_GATEKEEPER_DOMAIN = "gatekeeper.thaiticketmajor.com"

# Stage 2: bad credentials do not fix themselves, and the main loop re-enters
# the login handler on every pass while the URL stays on /login. Without a cap
# that becomes an endless stream of failed logins that can lock the account.
# After the cap, login is handed to the user.
CONST_GOLIVEASIA_LOGIN_MAX_ATTEMPTS = 3
CONST_GOLIVEASIA_LOGIN_RETRY_COOLDOWN = 15

# Stage 10: the attendee page is re-entered every loop pass until it navigates
# away. Click Proceed once per page, retrying only if the page stays put.
CONST_GOLIVEASIA_ENROLL_MAX_CLICKS = 3
CONST_GOLIVEASIA_ENROLL_RETRY_COOLDOWN = 5

_state = {}


def _get_current_url(tab):
    return tab.url if hasattr(tab, 'url') else str(tab.target.url)


def _is_ttm_url(url):
    url_lower = (url or "").lower()
    return (
        CONST_GOLIVEASIA_TTM_DOMAIN in url_lower or
        CONST_GOLIVEASIA_TTM_WAIT_DOMAIN in url_lower or
        CONST_GOLIVEASIA_TTM_GATEKEEPER_DOMAIN in url_lower
    )


def _is_ttm_booking_url(url):
    url_lower = (url or "").lower()
    return CONST_GOLIVEASIA_TTM_DOMAIN in url_lower and any(page in url_lower for page in (
        'verify.php',
        'verify_condition',
        'zones.php',
        'fixed.php',
        'festival.php',
        'enroll.php',
    ))


def _is_event_or_sales_url(url):
    return '/event-detail/' in url or '/event/presale/' in url or '/sale' in url


def _remember_event_url(url):
    if _is_event_or_sales_url(url):
        _state["event_url"] = url
        _state["pending_event_url"] = url


def _get_restart_event_url(config_dict):
    for url in (
        _state.get("event_url", ""),
        _state.get("pending_event_url", ""),
        config_dict.get("homepage", ""),
    ):
        if url and _is_event_or_sales_url(url):
            return url
    return ""


def _get_goliveasia_retry_config(config_dict):
    advanced = config_dict.get("advanced", {})
    auto_reload_interval = advanced.get("auto_reload_page_interval", 5) or 5
    try:
        auto_reload_interval = float(auto_reload_interval)
    except (TypeError, ValueError):
        auto_reload_interval = 5

    def get_int(name, default, minimum=1):
        try:
            value = int(advanced.get(name, default) or default)
        except (TypeError, ValueError):
            value = default
        return max(minimum, value)

    def get_float(name, default, minimum=0.0):
        try:
            value = float(advanced.get(name, default) or default)
        except (TypeError, ValueError):
            value = default
        return max(minimum, value)

    return {
        "access_code_max_cycles": get_int("goliveasia_access_code_max_cycles", 1),
        "zone_round_cooldown": get_float(
            "goliveasia_zone_round_cooldown",
            max(auto_reload_interval, 10),
            minimum=1.0,
        ),
        "server_error_max_retry": get_int("server_error_max_retry", 3),
        "server_error_max_restarts": get_int("goliveasia_server_error_max_restarts", 2),
        "server_error_backoff_initial": get_float("goliveasia_server_error_backoff_initial", 60, minimum=1.0),
        "server_error_backoff_max": get_float("goliveasia_server_error_backoff_max", 300, minimum=1.0),
    }


def _get_goliveasia_pacing(config_dict):
    advanced = config_dict.get("advanced", {})

    def get_float(name, default, minimum=0.0):
        try:
            value = float(advanced.get(name, default) or default)
        except (TypeError, ValueError):
            value = default
        return max(minimum, value)

    return {
        "action_delay_multiplier": get_float("goliveasia_action_delay_multiplier", 1.0, minimum=0.5),
        "failed_zone_pause": get_float("goliveasia_failed_zone_pause", 3.0, minimum=0.0),
        "use_availability_fetch": advanced.get("goliveasia_use_availability_fetch", False),
    }


async def _goliveasia_action_sleep(config_dict, min_seconds, max_seconds):
    pacing = _get_goliveasia_pacing(config_dict)
    multiplier = pacing["action_delay_multiplier"]
    await asyncio.sleep(random.uniform(min_seconds * multiplier, max_seconds * multiplier))


def _access_code_signature(config_dict):
    return "\n".join(_get_access_codes(config_dict))


def _clear_access_code_pause_if_stale(url, config_dict):
    pause = _state.get("access_code_pause")
    if not pause:
        return

    if pause.get("url") != url or pause.get("code_signature") != _access_code_signature(config_dict):
        _state.pop("access_code_pause", None)
        attempts = _state.get("access_code_attempts", {})
        attempts.pop(url, None)
        attempts.pop(pause.get("url"), None)


def _notify_goliveasia_attention_once(config_dict, key, message, debug):
    notified = _state.setdefault("attention_notifications", set())
    if key in notified:
        return
    notified.add(key)

    print(message)
    debug.log(message)

    try:
        play_sound_while_ordering(config_dict)
    except Exception as exc:
        debug.log(f"[GOLIVEASIA ATTENTION] Sound notification failed: {str(exc)}")

    advanced = config_dict.get("advanced", {})
    verbose = advanced.get("verbose", False)
    webhook_url = advanced.get("discord_webhook_url", "")
    if webhook_url:
        util.send_discord_webhook_async(
            webhook_url,
            "ticket",
            "goliveasia",
            verbose=verbose,
            custom_message=message,
        )

    bot_token = advanced.get("telegram_bot_token", "")
    chat_id = advanced.get("telegram_chat_id", "")
    if bot_token and chat_id:
        util.send_telegram_message_async(
            bot_token,
            chat_id,
            "ticket",
            "goliveasia",
            verbose=verbose,
            custom_message=message,
        )


async def _handle_goliveasia_pauses(tab, url, config_dict, debug):
    now = time.time()

    if 'verify.php' in (url or '').lower():
        _clear_access_code_pause_if_stale(url, config_dict)
        pause = _state.get("access_code_pause")
        if pause and pause.get("url") == url:
            last_log_at = pause.get("last_log_at", 0)
            if now - last_log_at > 30:
                debug.log("[GOLIVEASIA VERIFY] Access-code attempts exhausted; paused for manual action")
                pause["last_log_at"] = now
            await asyncio.sleep(random.uniform(0.8, 1.2))
            return True
    else:
        pause = _state.pop("access_code_pause", None)
        if pause:
            _state.get("access_code_attempts", {}).pop(pause.get("url"), None)

    zone_cooldown_until = _state.get("zone_retry_after", 0)
    if 'zones.php' in (url or '').lower() and zone_cooldown_until > now:
        last_log_at = _state.get("zone_cooldown_last_log_at", 0)
        if now - last_log_at > 30:
            remaining = zone_cooldown_until - now
            debug.log(f"[GOLIVEASIA ZONE] Round cooldown active, retrying in {remaining:.1f}s")
            _state["zone_cooldown_last_log_at"] = now
        await asyncio.sleep(random.uniform(0.8, 1.2))
        return True

    if zone_cooldown_until and zone_cooldown_until <= now:
        _state["fail_list"] = []
        _state["zone_retry_after"] = 0
        _state["zone_cooldown_last_log_at"] = 0
        debug.log("[GOLIVEASIA ZONE] Round cooldown finished; retrying matching zones")
    elif 'zones.php' not in (url or '').lower():
        _state["zone_cooldown_last_log_at"] = 0

    server_backoff_until = _state.get("server_error_backoff_until", 0)
    if _is_ttm_url(url) and server_backoff_until > now:
        last_log_at = _state.get("server_error_backoff_last_log_at", 0)
        if now - last_log_at > 30:
            remaining = server_backoff_until - now
            debug.log(f"[GOLIVEASIA SERVER] Backoff active, retrying in {remaining:.1f}s")
            _state["server_error_backoff_last_log_at"] = now
        await asyncio.sleep(random.uniform(0.8, 1.2))
        return True

    if server_backoff_until and server_backoff_until <= now:
        _state["server_error_backoff_until"] = 0
        _state["server_error_backoff_last_log_at"] = 0
        debug.log("[GOLIVEASIA SERVER] Backoff finished; checking page again")

    return False


def _ordered_zones(zones, mode):
    if mode == CONST_FROM_BOTTOM_TO_TOP:
        return list(reversed(zones))
    if mode == CONST_RANDOM:
        shuffled = list(zones)
        random.shuffle(shuffled)
        return shuffled
    return zones


def _is_excluded_by_keyword(config_dict, row_text):
    keyword_exclude = config_dict.get("keyword_exclude", "")
    if keyword_exclude and row_text:
        return util.reset_row_text_if_match_keyword_exclude(config_dict, row_text)
    return False


def _seat_sort_key(seat):
    row = seat.get("row", "")
    number = seat.get("number")
    if number is None:
        number = 999999
    return (row, number)


def _select_target_seats(available_seats, ticket_number, allow_non_adjacent):
    if allow_non_adjacent or ticket_number <= 1:
        return available_seats[:ticket_number]

    seats_by_row = {}
    for seat in available_seats:
        row = seat.get("row", "")
        number = seat.get("number")
        if row and number is not None:
            seats_by_row.setdefault(row, []).append(seat)

    for row in sorted(seats_by_row.keys()):
        row_seats = sorted(seats_by_row[row], key=lambda item: item["number"])
        for start_index in range(0, len(row_seats)):
            block = [row_seats[start_index]]
            last_number = row_seats[start_index]["number"]
            for seat in row_seats[start_index + 1:]:
                if seat["number"] == last_number + 1:
                    block.append(seat)
                    last_number = seat["number"]
                    if len(block) >= ticket_number:
                        return block[:ticket_number]
                elif seat["number"] > last_number + 1:
                    break

    return []


def _get_section_from_url(url):
    parsed = urllib.parse.urlparse(url)
    query = urllib.parse.parse_qs(parsed.query)
    for key in ("zone", "section", "zoneName"):
        values = query.get(key)
        if values and values[0]:
            return values[0]
    return parsed.fragment


def _mark_current_zone_failed(url, debug, reason):
    section = _state.get("current_zone", "") or _get_section_from_url(url)
    if section:
        fail_list = _state.setdefault("fail_list", [])
        if section not in fail_list:
            fail_list.append(section)
        debug.log(f"[GOLIVEASIA SEAT] {reason} in {section}; marked failed")
    else:
        debug.log(f"[GOLIVEASIA SEAT] {reason}; section unknown")


async def _back_to_area_page(tab, config_dict):
    debug = util.create_debug_logger(config_dict)

    try:
        zones_url = _state.get("last_zones_url", "")
        if zones_url:
            debug.log(f"[GOLIVEASIA SEAT] Returning to zones page: {zones_url[:80]}...")
            await tab.get(zones_url)
        else:
            debug.log("[GOLIVEASIA SEAT] No stored zones URL; using browser history")
            await tab.evaluate("history.back()")

        pacing = _get_goliveasia_pacing(config_dict)
        await _goliveasia_action_sleep(config_dict, 1.0 + pacing["failed_zone_pause"], 2.0 + pacing["failed_zone_pause"])
    except Exception as exc:
        debug.log(f"[GOLIVEASIA SEAT] Failed to return to zones page: {str(exc)}")


async def _goto_login(tab, config_dict, source_url=None):
    debug = util.create_debug_logger(config_dict)

    if source_url:
        _remember_event_url(source_url)

    debug.log("[GOLIVEASIA LOGIN] Navigating to login page")
    await tab.get(CONST_GOLIVEASIA_LOGIN_URL)
    await asyncio.sleep(random.uniform(1.0, 2.0))


async def nodriver_goliveasia_handle_login_popup(tab, config_dict):
    """Stage 3: Detect and handle the 'Sign In to Proceed' overlay modal after BUY NOW click."""
    debug = util.create_debug_logger(config_dict)

    try:
        source_url = _get_current_url(tab)
        modal_result = await tab.evaluate('''
            (function() {
                // Check for the login dialog overlay
                var dialogs = document.querySelectorAll('[class*="dialog"], [class*="modal"], [role="dialog"]');
                for (var i = 0; i < dialogs.length; i++) {
                    var txt = dialogs[i].textContent || '';
                    if (txt.indexOf('Sign In') !== -1 || txt.indexOf('GO TO LOGIN') !== -1) {
                        // Close the modal if possible, then navigate directly to /login.
                        var btns = dialogs[i].querySelectorAll('button');
                        for (var j = 0; j < btns.length; j++) {
                            if (btns[j].textContent.trim() === 'CANCEL') {
                                btns[j].click();
                                return 'login_modal_cancel';
                            }
                        }
                        return 'login_modal_found';
                    }
                }
                return null;
            })()
        ''')

        if modal_result:
            debug.log(f"[GOLIVEASIA MODAL] {modal_result}")
            await asyncio.sleep(random.uniform(0.5, 1.0))

            await _goto_login(tab, config_dict, source_url)
            return True

    except Exception as exc:
        debug.log(f"[GOLIVEASIA MODAL] Error: {str(exc)}")

    return False


async def nodriver_goliveasia_event_page_buy_button(tab, config_dict):
    """Stage 3: Click a visible sale option when BUY NOW opens a dropdown menu."""
    debug = util.create_debug_logger(config_dict)

    try:
        result = await tab.evaluate('''
            (function() {
                function isVisible(el) {
                    if (!el) return false;
                    var rect = el.getBoundingClientRect();
                    var style = window.getComputedStyle(el);
                    return rect.width > 0 && rect.height > 0 &&
                        style.display !== 'none' &&
                        style.visibility !== 'hidden' &&
                        style.opacity !== '0';
                }

                var items = [];
                var candidates = document.querySelectorAll(
                    '[role="menuitem"], .el-dropdown-menu__item, li[class*="dropdown" i], a[class*="dropdown" i]'
                );
                for (var i = 0; i < candidates.length; i++) {
                    var el = candidates[i];
                    var text = (el.textContent || '').trim().replace(/\\s+/g, ' ');
                    if (!text || !isVisible(el)) continue;
                    items.push({ idx: i, text: text, score: 0 });
                }

                if (items.length === 0) return JSON.stringify({ clicked: false, reason: 'no_visible_items' });

                for (var j = 0; j < items.length; j++) {
                    var lower = items[j].text.toLowerCase();
                    if (lower.indexOf('general sales') !== -1 || lower.indexOf('general sale') !== -1) {
                        items[j].score += 100;
                    }
                    if (lower.indexOf('vip') !== -1 || lower.indexOf('upgrade') !== -1) {
                        items[j].score -= 25;
                    }
                    if (lower.indexOf('sold out') !== -1 || lower.indexOf('unavailable') !== -1) {
                        items[j].score -= 100;
                    }
                }

                items.sort(function(a, b) {
                    if (b.score !== a.score) return b.score - a.score;
                    return a.idx - b.idx;
                });

                var targetInfo = items[0];
                var target = candidates[targetInfo.idx];
                target.click();
                return JSON.stringify({
                    clicked: true,
                    text: targetInfo.text,
                    score: targetInfo.score
                });
            })()
        ''')

        data = json.loads(result) if result else {}
        if data.get("clicked"):
            debug.log(f"[GOLIVEASIA EVENT] Sale option clicked: {data.get('text', '')}")
            await asyncio.sleep(random.uniform(1.0, 2.0))
            return True

    except Exception as exc:
        debug.log(f"[GOLIVEASIA EVENT] Sale dropdown error: {str(exc)}")

    return False


async def nodriver_goliveasia_check_login_status(tab):
    """Stage 2: Check if user is logged in on golive-asia.com."""
    try:
        result = await tab.evaluate('''
            (function() {
                var body = document.body.innerText || '';
                if (body.indexOf('Hi,') !== -1 || body.indexOf('Logout') !== -1) return true;

                var loggedOutTextFound = false;
                var userElementFound = false;
                var els = document.querySelectorAll('a, button, [class*="login"], [class*="user"], [class*="avatar"]');
                for (var i = 0; i < els.length; i++) {
                    var txt = els[i].textContent || '';
                    var normalized = txt.trim().toLowerCase();
                    if (normalized === 'login' || normalized === 'sign in') loggedOutTextFound = true;
                    if (normalized.indexOf('logout') !== -1 || normalized.indexOf('my account') !== -1 || normalized.indexOf('profile') !== -1) return true;
                    if (els[i].className && String(els[i].className).match(/user|avatar/i)) userElementFound = true;
                }

                if (loggedOutTextFound) return false;
                if (userElementFound) return true;
                return null;
            })()
        ''')
        if result is None:
            return _state.get("login_completed", False)
        return result
    except Exception:
        return _state.get("login_completed", False)


# ---------- golive-asia.com (marketing site) ----------

async def nodriver_goliveasia_event_page(tab, config_dict):
    """Stage 3: Event/presale page on golive-asia.com — click BUY NOW to enter booking."""
    debug = util.create_debug_logger(config_dict)

    # Guard: don't keep clicking BUY NOW in a loop
    if _state.get("buy_now_clicked", False):
        dropdown_handled = await nodriver_goliveasia_event_page_buy_button(tab, config_dict)
        if dropdown_handled:
            return True

        # Check if a login modal appeared
        modal_handled = await nodriver_goliveasia_handle_login_popup(tab, config_dict)
        if modal_handled:
            return True

        # Check if we've navigated away (to login or thaiticketmajor)
        current_url = tab.url if hasattr(tab, 'url') else str(tab.target.url)
        if 'thaiticketmajor' in current_url or '/login' in current_url:
            return True

        # Still on event page after click — wait for navigation
        debug.log("[GOLIVEASIA EVENT] Waiting for navigation after BUY NOW...")
        return False

    debug.log("[GOLIVEASIA EVENT] Looking for purchase/queue button")

    try:
        await _goliveasia_action_sleep(config_dict, 0.8, 1.6)

        # Check if logged in first
        is_logged_in = await nodriver_goliveasia_check_login_status(tab)
        if not is_logged_in:
            debug.log("[GOLIVEASIA EVENT] Not logged in — redirecting to login")
            current_url = _get_current_url(tab)
            await _goto_login(tab, config_dict, current_url)
            return True

        clicked = await tab.evaluate('''
            (function() {
                var btns = document.querySelectorAll('button');
                for (var i = 0; i < btns.length; i++) {
                    var txt = (btns[i].textContent || '').toUpperCase();
                    if (txt.indexOf('BUY NOW') !== -1 || txt.indexOf('QUEUE NOW') !== -1) {
                        btns[i].click();
                        return txt.trim();
                    }
                }
                return '';
            })()
        ''')

        if clicked:
            debug.log(f"[GOLIVEASIA EVENT] Purchase button clicked: {clicked}")
            _state["buy_now_clicked"] = True
            await asyncio.sleep(random.uniform(1.0, 2.0))

            # Check if login modal appeared instead of redirect
            modal_handled = await nodriver_goliveasia_handle_login_popup(tab, config_dict)
            if modal_handled:
                return True

            dropdown_handled = await nodriver_goliveasia_event_page_buy_button(tab, config_dict)
            if dropdown_handled:
                return True

            return True
        else:
            # Maybe ticket is UNAVAILABLE — check for countdown
            unavailable = await tab.evaluate('''
                (function() {
                    var btns = document.querySelectorAll('button[disabled]');
                    for (var i = 0; i < btns.length; i++) {
                        var txt = btns[i].textContent || '';
                        if (txt.indexOf('UNAVAILABLE') !== -1) return true;
                    }
                    return false;
                })()
            ''')
            if unavailable:
                debug.log("[GOLIVEASIA EVENT] Ticket UNAVAILABLE (countdown)")
            else:
                debug.log("[GOLIVEASIA EVENT] Purchase/queue button not found")

    except Exception as exc:
        debug.log(f"[GOLIVEASIA EVENT] Error: {str(exc)}")

    return False


async def nodriver_goliveasia_login(tab, config_dict):
    """Stage 2: Login page on golive-asia.com/login — auto-fill email/password."""
    debug = util.create_debug_logger(config_dict)

    golive_account = config_dict.get("accounts", {}).get("goliveasia_account", "").strip()
    # Do not strip the password: leading/trailing spaces may be part of it.
    golive_password = config_dict.get("accounts", {}).get("goliveasia_password", "")

    if len(golive_account) < 3 or len(golive_password) == 0:
        debug.log("[GOLIVEASIA LOGIN] No credentials configured")
        return False

    if _state.get("login_handed_to_user", False):
        return False

    attempts = _state.get("login_attempts", 0)
    if attempts >= CONST_GOLIVEASIA_LOGIN_MAX_ATTEMPTS:
        _state["login_handed_to_user"] = True
        _notify_goliveasia_attention_once(
            config_dict,
            "login_attempts_exhausted",
            f"[GOLIVEASIA LOGIN] Login did not succeed after {attempts} attempts. "
            "Check the Go Live Asia account and password in settings, then log in manually.",
            debug,
        )
        return False

    last_attempt_at = _state.get("login_last_attempt_at", 0)
    if attempts > 0 and time.time() - last_attempt_at < CONST_GOLIVEASIA_LOGIN_RETRY_COOLDOWN:
        return False

    debug.log(f"[GOLIVEASIA LOGIN] Attempting login with: {golive_account[:3]}***")

    try:
        await asyncio.sleep(random.uniform(0.8, 1.2))

        # Site uses Element Plus (el-input) — inputs have dynamic IDs
        # Target by position: first input = email, second input = password
        filled = await tab.evaluate(f'''
            (function() {{
                var inputs = document.querySelectorAll('input.el-input__inner');
                var emailInput = null;
                var passwordInput = null;

                for (var i = 0; i < inputs.length; i++) {{
                    if (inputs[i].type === 'text' && !emailInput) emailInput = inputs[i];
                    if (inputs[i].type === 'password' && !passwordInput) passwordInput = inputs[i];
                }}

                if (!emailInput || !passwordInput) return 'inputs_not_found';

                // Fill email via Vue-compatible method
                emailInput.value = {json.dumps(golive_account)};
                emailInput.dispatchEvent(new Event('input', {{ bubbles: true }}));

                // Fill password
                passwordInput.value = {json.dumps(golive_password)};
                passwordInput.dispatchEvent(new Event('input', {{ bubbles: true }}));

                return 'ok';
            }})()
        ''')

        debug.log(f"[GOLIVEASIA LOGIN] Fill result: {filled}")

        if filled != 'ok':
            return False

        await asyncio.sleep(random.uniform(0.3, 0.6))

        # Click login button
        clicked = await tab.evaluate('''
            (function() {
                var buttons = document.querySelectorAll('button.el-button--primary.button');
                for (var i = 0; i < buttons.length; i++) {
                    if (buttons[i].textContent.trim() === 'Login') {
                        buttons[i].click();
                        return true;
                    }
                }
                return false;
            })()
        ''')

        if clicked:
            _state["login_attempts"] = attempts + 1
            _state["login_last_attempt_at"] = time.time()
            debug.log(
                f"[GOLIVEASIA LOGIN] Login button clicked (attempt {attempts + 1}/"
                f"{CONST_GOLIVEASIA_LOGIN_MAX_ATTEMPTS}), waiting for redirect..."
            )
            for _ in range(20):
                await asyncio.sleep(0.5)
                current_url = tab.url if hasattr(tab, 'url') else str(tab.target.url)
                if '/login' not in current_url:
                    _state["login_completed"] = True
                    _state["login_attempts"] = 0
                    debug.log(f"[GOLIVEASIA LOGIN] Redirected to: {current_url[:60]}...")
                    target_url = _state.pop("pending_event_url", "") or config_dict.get("homepage", "")
                    if target_url and _is_event_or_sales_url(target_url) and target_url not in current_url:
                        debug.log(f"[GOLIVEASIA LOGIN] Navigating to target event: {target_url[:60]}...")
                        await tab.get(target_url)
                        await asyncio.sleep(random.uniform(1.0, 2.0))
                    return True
            debug.log("[GOLIVEASIA LOGIN] No redirect after 10s")
        else:
            debug.log("[GOLIVEASIA LOGIN] Login button not found")

    except Exception as exc:
        debug.log(f"[GOLIVEASIA LOGIN] Error: {str(exc)}")

    return False


# ---------- golive-asia.thaiticketmajor.com (booking engine) ----------

def _get_access_codes(config_dict):
    advanced = config_dict.get("advanced", {})
    accounts = config_dict.get("accounts", {})
    raw_code = advanced.get("discount_code", "") or accounts.get("discount_code", "")
    if not raw_code:
        return []

    codes = []
    for chunk in str(raw_code).replace("\r", "\n").replace(";", "\n").split("\n"):
        code = chunk.strip()
        if code:
            codes.append(code)
    return codes


async def _focus_tab_for_manual_action(tab, debug):
    try:
        if hasattr(tab, "activate"):
            await tab.activate()
    except Exception as exc:
        debug.log(f"[GOLIVEASIA QUEUE] Browser tab activate failed: {str(exc)}")

    try:
        await tab.evaluate('''
            (function() {
                window.focus();
                if (document.body) document.body.focus();
                return true;
            })()
        ''')
    except Exception:
        pass


async def _notify_human_verification_required(tab, config_dict, debug):
    current_url = _get_current_url(tab)
    notified_url = _state.get("ttm_human_verification_notified_url", "")
    last_notified_at = _state.get("ttm_human_verification_notified_at", 0)
    now = time.time()
    if notified_url == current_url and now - last_notified_at < 300:
        return

    message = "[GoLive Asia] Human verification required. Please check your computer."
    debug.log("[GOLIVEASIA QUEUE] Human verification required; notifying user")
    _state["ttm_human_verification_notified_url"] = current_url
    _state["ttm_human_verification_notified_at"] = now

    try:
        play_sound_while_ordering(config_dict)
    except Exception as exc:
        debug.log(f"[GOLIVEASIA QUEUE] Sound notification failed: {str(exc)}")

    advanced = config_dict.get("advanced", {})
    verbose = advanced.get("verbose", False)
    webhook_url = advanced.get("discord_webhook_url", "")
    if webhook_url:
        util.send_discord_webhook_async(
            webhook_url,
            "ticket",
            "goliveasia",
            verbose=verbose,
            custom_message=message,
        )

    bot_token = advanced.get("telegram_bot_token", "")
    chat_id = advanced.get("telegram_chat_id", "")
    if bot_token and chat_id:
        util.send_telegram_message_async(
            bot_token,
            chat_id,
            "ticket",
            "goliveasia",
            verbose=verbose,
            custom_message=message,
        )

    await _focus_tab_for_manual_action(tab, debug)


async def nodriver_goliveasia_verify(tab, config_dict):
    """Stage 7: Detect human-verification challenges on any GoLive-related page."""
    debug = util.create_debug_logger(config_dict)

    try:
        result = await tab.evaluate('''
            (function() {
                var bodyText = document.body ? (document.body.textContent || '') : '';
                var bodyLower = bodyText.toLowerCase();
                return (
                    bodyLower.indexOf('verify you are human') !== -1 ||
                    bodyLower.indexOf('complete the challenge below') !== -1 ||
                    bodyLower.indexOf('drag the slider to set the time') !== -1
                );
            })()
        ''')

        if result:
            await _notify_human_verification_required(tab, config_dict, debug)
            return True

    except Exception as exc:
        debug.log(f"[GOLIVEASIA QUEUE] Human verification detection error: {str(exc)}")

    return False


async def _detect_server_error_page(tab):
    """Detect generic transient server-error pages before URL-specific routing."""
    try:
        result = await tab.evaluate('''
            (function() {
                if (!document.body) {
                    return JSON.stringify({ isServerError: false });
                }

                var bodyText = document.body.textContent || '';
                var bodyLower = bodyText.toLowerCase();
                var serverErrors = [
                    '500 internal server error',
                    '502 bad gateway',
                    '503 service unavailable',
                    '504 gateway timeout',
                    'bad gateway',
                    'service unavailable',
                    'gateway timeout'
                ];

                for (var i = 0; i < serverErrors.length; i++) {
                    if (bodyLower.indexOf(serverErrors[i]) !== -1) {
                        return JSON.stringify({ isServerError: true, error: serverErrors[i] });
                    }
                }

                var trimmed = bodyLower.trim();
                if (/^50[0234]\\b/.test(trimmed)) {
                    return JSON.stringify({ isServerError: true, error: trimmed.substring(0, 32) });
                }

                return JSON.stringify({ isServerError: false });
            })()
        ''')
        data = json.loads(result) if result else {}
        return data if data.get("isServerError") else None
    except Exception:
        return None


async def nodriver_goliveasia_error_handler(tab, url, config_dict):
    """Stage 12: Reload transient 5xx pages, then restart from event page after repeated failures."""
    data = await _detect_server_error_page(tab)
    if not data:
        _state.pop("server_error_retries", None)
        _state.pop("server_error_restart_counts", None)
        _state.pop("server_error_backoff_seconds", None)
        _state.pop("server_error_backoff_until", None)
        _state.pop("server_error_backoff_last_log_at", None)
        return False

    debug = util.create_debug_logger(config_dict)
    now = time.time()
    retry_config = _get_goliveasia_retry_config(config_dict)
    max_retries = retry_config["server_error_max_retry"]
    retry_state = _state.setdefault("server_error_retries", {})
    attempt = retry_state.setdefault(url, {"count": 0, "last_action_at": 0})

    if now - attempt.get("last_action_at", 0) < 10:
        return True

    error = data.get("error", "server error")
    if attempt.get("count", 0) < max_retries:
        attempt["count"] = attempt.get("count", 0) + 1
        attempt["last_action_at"] = now
        debug.log(
            f"[GOLIVEASIA SERVER] {error}; reloading current page "
            f"({attempt['count']}/{max_retries})"
        )
        await tab.reload()
        await asyncio.sleep(random.uniform(1.0, 2.0))
        return True

    restart_url = _get_restart_event_url(config_dict)
    if restart_url:
        restart_counts = _state.setdefault("server_error_restart_counts", {})
        restart_count = restart_counts.get(restart_url, 0)
        max_restarts = retry_config["server_error_max_restarts"]
        if restart_count >= max_restarts:
            current_backoff = _state.get("server_error_backoff_seconds", 0)
            if current_backoff <= 0:
                current_backoff = retry_config["server_error_backoff_initial"]
            backoff_seconds = min(current_backoff, retry_config["server_error_backoff_max"])
            _state["server_error_backoff_seconds"] = min(
                backoff_seconds * 2,
                retry_config["server_error_backoff_max"],
            )
            _state["server_error_backoff_until"] = now + backoff_seconds
            _state["server_error_backoff_last_log_at"] = 0
            attempt["last_action_at"] = now
            message = (
                "[GoLive Asia] Server error retry limit reached. "
                f"Backing off for {backoff_seconds:.0f}s before trying again."
            )
            _notify_goliveasia_attention_once(config_dict, "server_error_backoff", message, debug)
            return True

        debug.log(
            f"[GOLIVEASIA SERVER] {error}; max retries reached, restarting from event page"
        )
        restart_counts[restart_url] = restart_count + 1
        _state["buy_now_clicked"] = False
        _state["ttm_wait_enter_time"] = None
        _state["queue_it_enter_time"] = None
        _state["ttm_wait_logged"] = False
        _state["ttm_wait_join_logged"] = False
        _state["ttm_wait_queue_id"] = ""
        _state["ttm_wait_queue_state"] = ""
        _state["last_zones_url"] = ""
        _state["current_zone"] = ""
        _state["access_code_attempts"] = {}
        _state["server_error_retries"] = {}
        _state["pending_event_url"] = restart_url
        await tab.get(restart_url)
        await asyncio.sleep(random.uniform(1.0, 2.0))
        return True

    debug.log(f"[GOLIVEASIA SERVER] {error}; max retries reached but event URL is unknown")
    attempt["last_action_at"] = now
    await asyncio.sleep(random.uniform(1.0, 2.0))
    return True


async def nodriver_goliveasia_order_access_code(tab, config_dict):
    """Stage 8: Access-code gate for presale/member/exclusive entry."""
    debug = util.create_debug_logger(config_dict)
    codes = _get_access_codes(config_dict)

    if not codes:
        debug.log("[GOLIVEASIA VERIFY] Access code required; set advanced.discount_code")
        return False

    current_url = _get_current_url(tab)
    _clear_access_code_pause_if_stale(current_url, config_dict)
    if _state.get("access_code_pause"):
        return False

    retry_config = _get_goliveasia_retry_config(config_dict)
    attempts = _state.setdefault("access_code_attempts", {})
    attempt = attempts.setdefault(current_url, {"index": 0, "cycle": 0, "cycle_waiting": False, "last_submit_at": 0})
    elapsed = time.time() - attempt.get("last_submit_at", 0)
    if elapsed < 8:
        return False

    code_index = attempt.get("index", 0)
    if code_index >= len(codes):
        if not attempt.get("cycle_waiting", False):
            attempt["cycle"] = attempt.get("cycle", 0) + 1
            attempt["cycle_waiting"] = True
        max_cycles = retry_config["access_code_max_cycles"]
        if attempt["cycle"] >= max_cycles:
            _state["access_code_pause"] = {
                "url": current_url,
                "code_signature": _access_code_signature(config_dict),
                "last_log_at": 0,
            }
            message = (
                "[GoLive Asia] All configured access codes were rejected. "
                "Paused for manual action."
            )
            _notify_goliveasia_attention_once(config_dict, f"access_code_exhausted:{current_url}", message, debug)
            return False

        if elapsed < 30:
            now = time.time()
            last_wait_log = attempt.get("last_wait_log_at", 0)
            if now - last_wait_log > 30:
                debug.log("[GOLIVEASIA VERIFY] All configured access codes tried; waiting before retry")
                attempt["last_wait_log_at"] = now
            return False
        code_index = 0
        attempt["index"] = 0
        attempt["cycle_waiting"] = False
        attempt["last_wait_log_at"] = 0

    try:
        rejection_result = await tab.evaluate('''
            (function() {
                if (!document.body) return 'document_not_ready';

                var bodyText = document.body.textContent || '';
                var bodyLower = bodyText.toLowerCase();
                if (bodyLower.indexOf('pass-code incorrect') === -1 &&
                    bodyLower.indexOf('passcode incorrect') === -1 &&
                    bodyLower.indexOf('code incorrect') === -1 &&
                    bodyLower.indexOf('incorrect. please re-enter') === -1) {
                    return 'no_rejection';
                }

                function isVisible(el) {
                    if (!el) return false;
                    var rect = el.getBoundingClientRect();
                    var style = window.getComputedStyle(el);
                    return rect.width > 0 && rect.height > 0 &&
                        style.display !== 'none' &&
                        style.visibility !== 'hidden' &&
                        style.opacity !== '0';
                }

                var candidates = document.querySelectorAll(
                    'button, input[type="submit"], input[type="button"], a, [role="button"], .btn, [onclick]'
                );
                var fallback = null;
                for (var r = 0; r < candidates.length; r++) {
                    if (!isVisible(candidates[r])) continue;
                    var retryText = (
                        candidates[r].textContent ||
                        candidates[r].value ||
                        candidates[r].getAttribute('aria-label') ||
                        candidates[r].getAttribute('title') ||
                        ''
                    ).trim().toLowerCase();
                    if (!retryText) continue;
                    if (
                        retryText.indexOf('try again') !== -1 ||
                        retryText.indexOf('retry') !== -1 ||
                        retryText.indexOf('re-enter') !== -1
                    ) {
                        candidates[r].click();
                        return 'wrong_code_retry_clicked';
                    }
                    if (!fallback && (retryText === 'ok' || retryText === 'close' || retryText === 'confirm')) {
                        fallback = candidates[r];
                    }
                }
                if (fallback) {
                    fallback.click();
                    return 'wrong_code_retry_clicked';
                }
                return 'wrong_code_waiting';
            })()
        ''')
        if rejection_result == "wrong_code_retry_clicked":
            debug.log("[GOLIVEASIA VERIFY] Access code rejected; clicked Try Again before next code")
            attempt["last_submit_at"] = time.time() - 6
            await asyncio.sleep(random.uniform(1.0, 2.0))
            return False
        if rejection_result == "wrong_code_waiting":
            debug.log("[GOLIVEASIA VERIFY] Access code rejected; Try Again button not found yet")
            attempt["last_submit_at"] = time.time()
            await asyncio.sleep(random.uniform(0.8, 1.5))
            return False
    except Exception as exc:
        debug.log(f"[GOLIVEASIA VERIFY] Rejection check error: {str(exc)}")

    access_code = codes[code_index]
    access_code_json = json.dumps(access_code)
    debug.log(f"[GOLIVEASIA VERIFY] Entering access code #{code_index + 1}: {access_code}")

    try:
        result = await tab.evaluate(f'''
            (function() {{
                function fire(el) {{
                    el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                    el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                }}

                if (!document.body) {{
                    return 'document_not_ready';
                }}

                var bodyText = document.body.textContent || '';
                var bodyLower = bodyText.toLowerCase();
                var buttons = document.querySelectorAll('button, input[type="submit"]');

                var input = document.querySelector(
                    'input[type="text"], input:not([type]), textarea, input[placeholder*="access" i], input[aria-label*="access" i]'
                );
                if (!input) return 'input_not_found';

                input.focus();
                input.value = {access_code_json};
                fire(input);

                for (var i = 0; i < buttons.length; i++) {{
                    var txt = (buttons[i].textContent || buttons[i].value || '').trim().toLowerCase();
                    if (txt === 'ok' || txt.indexOf('submit') !== -1 || txt.indexOf('confirm') !== -1) {{
                        buttons[i].click();
                        return 'submitted';
                    }}
                }}

                return 'button_not_found';
            }})()
        ''')

        if result == "submitted":
            attempt["index"] = code_index + 1
            attempt["last_submit_at"] = time.time()
            await asyncio.sleep(random.uniform(1.0, 2.0))
            return True

        if result in ("wrong_code_retry_clicked", "wrong_code_waiting"):
            debug.log("[GOLIVEASIA VERIFY] Access code rejected; preparing next configured code")
            attempt["last_submit_at"] = time.time()
            await asyncio.sleep(random.uniform(0.8, 1.5))
            return False

        debug.log(f"[GOLIVEASIA VERIFY] Access code result: {result}")
        return False

    except Exception as exc:
        debug.log(f"[GOLIVEASIA VERIFY] Error: {str(exc)}")
        return False


async def nodriver_goliveasia_ticket_agree(tab, config_dict):
    """Stage 9: Conditions page — accept T&Cs and click Buy Ticket."""
    debug = util.create_debug_logger(config_dict)
    debug.log("[GOLIVEASIA TTM] On conditions page")

    try:
        await _goliveasia_action_sleep(config_dict, 0.9, 1.8)

        # Check the T&C checkbox
        checked = await tab.evaluate('''
            (function() {
                var cb = document.querySelector('input[type="checkbox"]');
                if (cb && !cb.checked) {
                    cb.click();
                    return true;
                }
                return cb ? cb.checked : false;
            })()
        ''')
        debug.log(f"[GOLIVEASIA TTM] Checkbox checked: {checked}")

        await asyncio.sleep(random.uniform(0.3, 0.5))

        # Click "Buy Ticket" button
        clicked = await tab.evaluate('''
            (function() {
                var buttons = document.querySelectorAll('button');
                for (var i = 0; i < buttons.length; i++) {
                    var txt = buttons[i].textContent.trim().toLowerCase();
                    if (txt === 'buy ticket') {
                        buttons[i].click();
                        return true;
                    }
                }
                return false;
            })()
        ''')

        if clicked:
            debug.log("[GOLIVEASIA TTM] Buy Ticket clicked")
            await asyncio.sleep(random.uniform(1.0, 2.0))
            return True
        else:
            debug.log("[GOLIVEASIA TTM] Buy Ticket button not found")

    except Exception as exc:
        debug.log(f"[GOLIVEASIA TTM] Error: {str(exc)}")

    return False


async def nodriver_goliveasia_date_auto_select(tab, config_dict):
    """Stage 4: Zones page date selector — choose #rdId before selecting a section."""
    debug = util.create_debug_logger(config_dict)

    date_auto_select = config_dict.get("date_auto_select", {})
    auto_select_mode = date_auto_select.get("mode", CONST_FROM_TOP_TO_BOTTOM)
    date_keyword = date_auto_select.get("date_keyword", "").strip()
    date_auto_fallback = config_dict.get("date_auto_fallback", False)

    try:
        await asyncio.sleep(random.uniform(0.3, 0.6))

        dates_json = await tab.evaluate('''
            (function() {
                var select = document.querySelector('select#rdId, select[name="rdId"]');
                if (!select) return JSON.stringify({ found: false, current: "", options: [] });

                var options = [];
                for (var i = 0; i < select.options.length; i++) {
                    var opt = select.options[i];
                    var text = (opt.textContent || '').trim();
                    var value = opt.value || '';
                    if (value && !opt.disabled) {
                        options.push({
                            idx: i,
                            text: text,
                            value: value,
                            selected: opt.selected
                        });
                    }
                }

                return JSON.stringify({
                    found: true,
                    current: select.value || "",
                    options: options
                });
            })()
        ''')

        date_info = json.loads(dates_json) if dates_json else {}
        if not date_info.get("found"):
            return True

        current_round = date_info.get("current", "")
        if current_round:
            _state["selected_round"] = current_round
            debug.log(f"[GOLIVEASIA DATE] Round already selected: {current_round}")
            return True

        if not date_auto_select.get("enable", True):
            debug.log("[GOLIVEASIA DATE] Date auto-select disabled, waiting for manual date selection")
            return False

        date_options = date_info.get("options", [])
        debug.log(f"[GOLIVEASIA DATE] Found {len(date_options)} date options")
        if len(date_options) == 0:
            debug.log("[GOLIVEASIA DATE] No selectable dates")
            return False

        matched_dates = []
        if len(date_keyword) == 0:
            matched_dates = date_options
        else:
            debug.log(f"[GOLIVEASIA DATE] Matching keyword: {date_keyword}")
            for date_item in date_options:
                row_text = date_item.get("text", "")
                debug.log(f"[GOLIVEASIA DATE] row_text: {row_text}")
                if util.is_row_match_keyword(date_keyword, row_text):
                    matched_dates.append(date_item)
                    if auto_select_mode == CONST_FROM_TOP_TO_BOTTOM:
                        break

        debug.log(f"[GOLIVEASIA DATE] Matched {len(matched_dates)} dates")

        if len(matched_dates) == 0:
            if date_auto_fallback:
                matched_dates = date_options
                debug.log("[GOLIVEASIA DATE] date_auto_fallback=true, selecting from all dates")
            else:
                debug.log("[GOLIVEASIA DATE] date_auto_fallback=false, waiting for manual date selection")
                return False

        target_date = util.get_target_item_from_matched_list(matched_dates, auto_select_mode)
        if not target_date:
            debug.log("[GOLIVEASIA DATE] No target date selected")
            return False

        target_value = target_date.get("value", "")
        target_text = target_date.get("text", "")
        debug.log(f"[GOLIVEASIA DATE] Selecting date: {target_text} ({target_value})")

        selected = await tab.evaluate(f'''
            (function() {{
                var select = document.querySelector('select#rdId, select[name="rdId"]');
                if (!select) return false;
                select.value = {json.dumps(target_value)};
                select.dispatchEvent(new Event('input', {{ bubbles: true }}));
                select.dispatchEvent(new Event('change', {{ bubbles: true }}));
                return select.value === {json.dumps(target_value)};
            }})()
        ''')

        if selected:
            _state["selected_round"] = target_value
            await asyncio.sleep(random.uniform(1.0, 1.5))
            return True

        debug.log("[GOLIVEASIA DATE] Failed to set date select value")

    except Exception as exc:
        debug.log(f"[GOLIVEASIA DATE] Error: {str(exc)}")

    return False


async def nodriver_goliveasia_get_sections(tab, config_dict):
    """Stage 5: Read the Seats Available popup data without opening the popup."""
    debug = util.create_debug_logger(config_dict)

    try:
        availability_json = await tab.evaluate('''
            (async function() {
                var select = document.querySelector('select#rdId, select[name="rdId"]');
                var round = select ? select.value : '';
                if (!round) {
                    var params = new URLSearchParams(location.search);
                    round = params.get('rdId') || params.get('round') || '';
                }
                if (!round) return JSON.stringify([]);

                try {
                    var response = await fetch('zonesavail.php?round=' + encodeURIComponent(round), {
                        credentials: 'include'
                    });
                    var html = await response.text();
                    var doc = new DOMParser().parseFromString(html, 'text/html');
                    var rows = doc.querySelectorAll('#avail_data tbody tr, table tbody tr');
                    var zones = [];

                    for (var i = 0; i < rows.length; i++) {
                        var row = rows[i];
                        var cells = row.querySelectorAll('td');
                        if (cells.length < 2) continue;

                        var sectionText = (cells[0].textContent || '').trim();
                        var statusText = (cells[1].textContent || '').trim();
                        var onclick = row.getAttribute('onclick') || '';
                        var section = '';
                        var type = 'fixed';

                        var link = cells[0].querySelector('a[id]');
                        if (link && link.id) section = link.id;

                        var match = onclick.match(/gonextstep\\(['"]([^'"]+)['"]\\s*,\\s*['"]([^'"]+)['"]/);
                        if (match) {
                            type = match[1].replace(/\\.php$/, '');
                            section = match[2];
                        }

                        if (!section) {
                            section = sectionText.split(/\\s+/)[0];
                        }

                        if (section && /available/i.test(statusText)) {
                            zones.push({
                                type: type,
                                section: section,
                                text: sectionText,
                                status: statusText,
                                idx: i
                            });
                        }
                    }

                    return JSON.stringify(zones);
                } catch (err) {
                    return JSON.stringify([]);
                }
            })()
        ''')

        available_zones = json.loads(availability_json) if availability_json else []
        if available_zones:
            debug.log(
                f"[GOLIVEASIA AVAIL] Found available zones: "
                f"{[zone.get('text') or zone.get('section') for zone in available_zones]}"
            )
        else:
            debug.log("[GOLIVEASIA AVAIL] No available-zone rows found")
        return available_zones

    except Exception as exc:
        debug.log(f"[GOLIVEASIA AVAIL] Error: {str(exc)}")

    return []


async def nodriver_goliveasia_area_auto_select(tab, config_dict):
    """Stage 5: Zone/section selection page (Step 1/4) — select area from image map."""
    debug = util.create_debug_logger(config_dict)

    area_auto_select = config_dict.get("area_auto_select", {})
    area_keyword = area_auto_select.get("area_keyword", "").strip()
    auto_select_mode = area_auto_select.get("mode", CONST_FROM_TOP_TO_BOTTOM)

    debug.log(f"[GOLIVEASIA ZONE] keyword: {area_keyword}, mode: {auto_select_mode}")

    try:
        await _goliveasia_action_sleep(config_dict, 0.9, 1.8)

        if not area_auto_select.get("enable", True):
            debug.log("[GOLIVEASIA ZONE] Area auto-select disabled, waiting for manual section selection")
            return False

        # Gather all area zones from the image map
        zones_json = await tab.evaluate('''
            (function() {
                var areas = document.querySelectorAll('area');
                var zones = [];
                for (var i = 0; i < areas.length; i++) {
                    var href = areas[i].href || '';
                    var match = href.match(/#(\\w+)\\.php#(\\w+)/);
                    if (match) {
                        zones.push({
                            idx: i,
                            type: match[1],  // "fixed" or "festival"
                            section: match[2],
                            href: href
                        });
                    }
                }
                return JSON.stringify(zones);
            })()
        ''')

        zones = json.loads(zones_json) if zones_json else []
        debug.log(f"[GOLIVEASIA ZONE] Found {len(zones)} zones: {[z['section'] for z in zones]}")

        if len(zones) == 0:
            debug.log("[GOLIVEASIA ZONE] No zones found on page")
            return False

        pacing = _get_goliveasia_pacing(config_dict)
        available_zones = []
        if pacing["use_availability_fetch"]:
            available_zones = await nodriver_goliveasia_get_sections(tab, config_dict)
        elif not _state.get("goliveasia_avail_fetch_skip_logged", False):
            debug.log("[GOLIVEASIA AVAIL] Skipping availability popup fetch to reduce booking-page request volume")
            _state["goliveasia_avail_fetch_skip_logged"] = True
        if available_zones:
            zones_by_section = {zone["section"]: zone for zone in zones}
            prioritized_zones = []
            for available_zone in available_zones:
                section = available_zone.get("section", "")
                zone = zones_by_section.get(section)
                if zone:
                    merged_zone = dict(zone)
                    merged_zone["availability_text"] = available_zone.get("text", "")
                    merged_zone["availability_status"] = available_zone.get("status", "")
                    prioritized_zones.append(merged_zone)

            if prioritized_zones:
                debug.log(
                    f"[GOLIVEASIA ZONE] Prioritizing available zones: "
                    f"{[zone.get('availability_text') or zone['section'] for zone in prioritized_zones]}"
                )
                zones = prioritized_zones
            else:
                debug.log("[GOLIVEASIA ZONE] Available rows did not match image-map zones; using image map")

        filtered_zones = []
        for zone in zones:
            row_text = " ".join([
                zone.get("section", ""),
                zone.get("availability_text", ""),
                zone.get("availability_status", ""),
            ]).strip()
            if _is_excluded_by_keyword(config_dict, row_text):
                debug.log(f"[GOLIVEASIA ZONE] Excluded by keyword_exclude: {row_text}")
                continue
            filtered_zones.append(zone)

        zones = filtered_zones
        if len(zones) == 0:
            debug.log("[GOLIVEASIA ZONE] All zones excluded by keyword_exclude")
            return False

        # Filter by keyword if provided
        matched = zones
        if area_keyword:
            matched = []
            for zone in zones:
                row_text = " ".join([
                    zone.get("section", ""),
                    zone.get("availability_text", ""),
                    zone.get("availability_status", ""),
                ]).strip()
                is_match_area = util.is_row_match_keyword(area_keyword, row_text)
                if not is_match_area:
                    keywords = [kw.strip() for kw in area_keyword.split(',') if kw.strip()]
                    for keyword in keywords:
                        if keyword.upper() in row_text.upper():
                            is_match_area = True
                            break

                if is_match_area:
                    matched.append(zone)

            if not matched:
                area_auto_fallback = config_dict.get('area_auto_fallback', False)
                if area_auto_fallback:
                    debug.log("[GOLIVEASIA ZONE] No keyword match, falling back to all zones")
                    matched = zones
                else:
                    debug.log("[GOLIVEASIA ZONE] No keyword match and fallback disabled")
                    return False

        fail_list = _state.setdefault("fail_list", [])
        if fail_list:
            matched = [zone for zone in matched if zone["section"] not in fail_list]
            debug.log(f"[GOLIVEASIA ZONE] Skipping failed zones: {fail_list}")

        if len(matched) == 0:
            retry_config = _get_goliveasia_retry_config(config_dict)
            cooldown = retry_config["zone_round_cooldown"]
            _state["zone_retry_after"] = time.time() + cooldown
            _state["zone_cooldown_last_log_at"] = 0
            debug.log(
                f"[GOLIVEASIA ZONE] No untried matching zones; "
                f"cooling down {cooldown:.1f}s before retrying the round"
            )
            return False

        # Pick target zone based on mode
        ordered = _ordered_zones(matched, auto_select_mode)
        target = ordered[0] if ordered else None

        if not target:
            debug.log("[GOLIVEASIA ZONE] No target zone selected")
            return False

        debug.log(f"[GOLIVEASIA ZONE] Selecting zone: {target['section']} ({target['type']})")
        _state["current_zone"] = target["section"]

        # Click the area element
        clicked = await tab.evaluate(f'''
            (function() {{
                var areas = document.querySelectorAll('area');
                if (areas[{target['idx']}]) {{
                    areas[{target['idx']}].click();
                    return true;
                }}
                return false;
            }})()
        ''')

        if clicked:
            debug.log(f"[GOLIVEASIA ZONE] Clicked zone {target['section']}")
            await _goliveasia_action_sleep(config_dict, 1.5, 3.0)
            return True
        else:
            debug.log("[GOLIVEASIA ZONE] Failed to click area element")

    except Exception as exc:
        debug.log(f"[GOLIVEASIA ZONE] Error: {str(exc)}")

    return False


async def nodriver_goliveasia_seat_auto_select(tab, config_dict):
    """Stage 5: Seat selection page (Step 2/4) — pick available seats from grid."""
    debug = util.create_debug_logger(config_dict)
    ticket_number = config_dict.get("ticket_number", 2)
    allow_non_adjacent = config_dict.get("advanced", {}).get("disable_adjacent_seat", False)

    debug.log(f"[GOLIVEASIA SEAT] Target ticket count: {ticket_number}")
    debug.log(f"[GOLIVEASIA SEAT] Allow non-adjacent seats: {allow_non_adjacent}")

    try:
        await _goliveasia_action_sleep(config_dict, 0.9, 1.8)

        # Find all available (clickable) seats
        seats_json = await tab.evaluate('''
            (function() {
                function parseSeat(raw) {
                    raw = raw || '';
                    var match = raw.match(/^([A-Za-z]+)-0*(\\d+)/);
                    if (!match) match = raw.match(/^([A-Za-z]+)\\s*0*(\\d+)/);
                    if (!match) return { row: '', number: null };
                    return {
                        row: match[1],
                        number: parseInt(match[2], 10)
                    };
                }

                var cells = document.querySelectorAll(
                    'td[id^="checkseat-"], div[id^="checkseat-"].seatuncheck, div[id^="checkseat-"][data-seat]'
                );
                var available = [];
                for (var i = 0; i < cells.length; i++) {
                    var cell = cells[i];
                    var style = window.getComputedStyle(cell);
                    var isSeatUnavailable = (
                        cell.classList.contains('seatnotavail') ||
                        cell.classList.contains('not-available') ||
                        cell.closest('.not-available')
                    );
                    if (!isSeatUnavailable && (
                        style.cursor === 'pointer' ||
                        cell.classList.contains('seatuncheck') ||
                        cell.getAttribute('data-seat') ||
                        cell.getAttribute('data-available') === 'true'
                    )) {
                        var rawSeat = cell.getAttribute('data-seat') ||
                            cell.getAttribute('title') ||
                            (cell.closest('td') ? cell.closest('td').getAttribute('title') : '') ||
                            cell.id.replace(/^checkseat-/, '') ||
                            cell.textContent.trim();
                        var parsedSeat = parseSeat(rawSeat);
                        available.push({
                            idx: i,
                            id: cell.id,
                            text: rawSeat,
                            row: parsedSeat.row,
                            number: parsedSeat.number
                        });
                    }
                }
                return JSON.stringify(available);
            })()
        ''')

        available_seats = json.loads(seats_json) if seats_json else []
        available_seats = sorted(available_seats, key=_seat_sort_key)
        debug.log(f"[GOLIVEASIA SEAT] Found {len(available_seats)} available seats")

        if len(available_seats) == 0:
            current_url = tab.url if hasattr(tab, 'url') else str(tab.target.url)
            _mark_current_zone_failed(current_url, debug, "No available seats")

            await _back_to_area_page(tab, config_dict)
            return True

        if len(available_seats) < ticket_number:
            current_url = tab.url if hasattr(tab, 'url') else str(tab.target.url)
            _mark_current_zone_failed(
                current_url,
                debug,
                f"Only {len(available_seats)} available seats for requested {ticket_number}"
            )

            await _back_to_area_page(tab, config_dict)
            return True

        # Select up to ticket_number seats
        to_select = _select_target_seats(available_seats, ticket_number, allow_non_adjacent)
        if len(to_select) < ticket_number:
            current_url = tab.url if hasattr(tab, 'url') else str(tab.target.url)
            reason = f"No adjacent block for requested {ticket_number}"
            if allow_non_adjacent:
                reason = f"Only {len(to_select)} selectable seats for requested {ticket_number}"
            _mark_current_zone_failed(current_url, debug, reason)

            await _back_to_area_page(tab, config_dict)
            return True

        selected_count = 0

        for seat in to_select:
            clicked = await tab.evaluate(f'''
                (function() {{
                    var el = document.getElementById("{seat['id']}");
                    if (el) {{ el.click(); return true; }}
                    return false;
                }})()
            ''')

            if clicked:
                selected_count += 1
                debug.log(f"[GOLIVEASIA SEAT] Selected seat: {seat['text']}")
            else:
                debug.log(f"[GOLIVEASIA SEAT] Could not click seat: {seat['id']}")

            await _goliveasia_action_sleep(config_dict, 0.7, 1.4)

        if selected_count < ticket_number:
            current_url = tab.url if hasattr(tab, 'url') else str(tab.target.url)
            _mark_current_zone_failed(
                current_url,
                debug,
                f"Selected {selected_count} seats for requested {ticket_number}"
            )

            await _back_to_area_page(tab, config_dict)
            return True

        await _goliveasia_action_sleep(config_dict, 1.0, 2.0)

        # Click "Book Now" link
        booked = await tab.evaluate('''
            (function() {
                var links = document.querySelectorAll('a');
                for (var i = 0; i < links.length; i++) {
                    if (links[i].textContent.trim() === 'Book Now') {
                        links[i].click();
                        return true;
                    }
                }
                return false;
            })()
        ''')

        if booked:
            debug.log("[GOLIVEASIA SEAT] Book Now clicked")
            await _goliveasia_action_sleep(config_dict, 1.5, 3.0)
            current_url = tab.url if hasattr(tab, 'url') else str(tab.target.url)
            if 'fixed.php' in current_url:
                _mark_current_zone_failed(current_url, debug, "Book Now did not advance")
                await _back_to_area_page(tab, config_dict)
            return True
        else:
            debug.log("[GOLIVEASIA SEAT] Book Now link not found")
            current_url = tab.url if hasattr(tab, 'url') else str(tab.target.url)
            _mark_current_zone_failed(current_url, debug, "Book Now link not found")
            await _back_to_area_page(tab, config_dict)
            return True

    except Exception as exc:
        debug.log(f"[GOLIVEASIA SEAT] Error: {str(exc)}")

    return False


async def nodriver_goliveasia_assign_ticket_number(tab, config_dict):
    """Stage 6: Festival/standing section — select quantity (no individual seats)."""
    debug = util.create_debug_logger(config_dict)
    ticket_number = config_dict.get("ticket_number", 2)

    debug.log(f"[GOLIVEASIA FESTIVAL] Target quantity: {ticket_number}")

    try:
        await _goliveasia_action_sleep(config_dict, 0.9, 1.8)

        # Festival sections typically have a quantity selector
        result = await tab.evaluate(f'''
            (function() {{
                function fireChange(el) {{
                    el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                    el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                }}

                var soldOutText = (document.body.innerText || '').toLowerCase();
                if (soldOutText.indexOf('sold out') !== -1 || soldOutText.indexOf('unavailable') !== -1) {{
                    return 'sold_out';
                }}

                // Look for quantity input.
                var qtyInput = document.querySelector(
                    'input[type="number"], input[name*="qty" i], input[name*="quantity" i], input[id*="qty" i], input[id*="quantity" i]'
                );
                if (qtyInput) {{
                    qtyInput.value = "{ticket_number}";
                    fireChange(qtyInput);
                    return 'quantity_set';
                }}

                // Some standing pages use a select dropdown for quantity.
                var selects = document.querySelectorAll('select');
                for (var i = 0; i < selects.length; i++) {{
                    var select = selects[i];
                    for (var j = 0; j < select.options.length; j++) {{
                        if (select.options[j].value === "{ticket_number}" || select.options[j].text.trim() === "{ticket_number}") {{
                            select.selectedIndex = j;
                            fireChange(select);
                            return 'select_set';
                        }}
                    }}
                }}

                // Look for +/- controls. For target 1, click plus once from zero.
                var plusBtn = document.querySelector(
                    '.btn-plus, .qty-plus, [data-action="plus"], [aria-label*="plus" i], [aria-label*="increase" i], button[class*="plus" i], a[class*="plus" i]'
                );
                if (plusBtn) {{
                    for (var i = 0; i < {ticket_number}; i++) {{
                        plusBtn.click();
                    }}
                    return 'plus_clicked';
                }}

                return 'no_quantity_control';
            }})()
        ''')

        debug.log(f"[GOLIVEASIA FESTIVAL] Quantity result: {result}")

        if result in ('no_quantity_control', 'sold_out'):
            current_url = tab.url if hasattr(tab, 'url') else str(tab.target.url)
            _mark_current_zone_failed(current_url, debug, f"Festival quantity result {result}")
            await _back_to_area_page(tab, config_dict)
            return True

        await _goliveasia_action_sleep(config_dict, 1.0, 2.0)

        # Click Book Now
        booked = await tab.evaluate('''
            (function() {
                var links = document.querySelectorAll('a');
                for (var i = 0; i < links.length; i++) {
                    if (links[i].textContent.trim() === 'Book Now') {
                        links[i].click();
                        return true;
                    }
                }
                return false;
            })()
        ''')

        if booked:
            debug.log("[GOLIVEASIA FESTIVAL] Book Now clicked")
            await _goliveasia_action_sleep(config_dict, 1.5, 3.0)
            current_url = tab.url if hasattr(tab, 'url') else str(tab.target.url)
            if 'festival.php' in current_url:
                _mark_current_zone_failed(current_url, debug, "Festival Book Now did not advance")
                await _back_to_area_page(tab, config_dict)
            return True
        else:
            current_url = tab.url if hasattr(tab, 'url') else str(tab.target.url)
            _mark_current_zone_failed(current_url, debug, "Festival Book Now link not found")
            await _back_to_area_page(tab, config_dict)
            return True

    except Exception as exc:
        debug.log(f"[GOLIVEASIA FESTIVAL] Error: {str(exc)}")

    return False


def _notify_order_reached(config_dict, message="[GOLIVEASIA] Order page reached!"):
    if _state.get("payment_logged", False):
        return

    print(message)
    play_sound_while_ordering(config_dict)
    send_discord_notification(config_dict, "order", "goliveasia")
    send_telegram_notification(config_dict, "order", "goliveasia")
    _state["payment_logged"] = True


async def nodriver_goliveasia_confirm_order(tab, config_dict):
    """Stage 10: Enrollment/details page — submit pre-filled attendee form."""
    debug = util.create_debug_logger(config_dict)
    debug.log("[GOLIVEASIA ENROLL] On attendee details page")
    _notify_order_reached(config_dict)

    current_url = _get_current_url(tab)
    if _state.get("enroll_click_url") != current_url:
        _state["enroll_click_url"] = current_url
        _state["enroll_click_count"] = 0
        _state["enroll_last_click_at"] = 0

    click_count = _state.get("enroll_click_count", 0)
    if click_count >= CONST_GOLIVEASIA_ENROLL_MAX_CLICKS:
        _notify_goliveasia_attention_once(
            config_dict,
            "enroll_stuck",
            "[GOLIVEASIA ENROLL] Still on the attendee details page after clicking Proceed. "
            "Please check the page and continue manually.",
            debug,
        )
        return False
    if click_count > 0 and time.time() - _state.get("enroll_last_click_at", 0) < CONST_GOLIVEASIA_ENROLL_RETRY_COOLDOWN:
        return False

    try:
        await asyncio.sleep(random.uniform(0.5, 1.0))

        # The form is pre-filled from account data — just click Proceed
        clicked = await tab.evaluate('''
            (function() {
                var buttons = document.querySelectorAll('button');
                for (var i = 0; i < buttons.length; i++) {
                    var txt = buttons[i].textContent.trim();
                    if (txt.indexOf('Proceed') !== -1 || txt.indexOf('Payment') !== -1) {
                        buttons[i].click();
                        return txt;
                    }
                }
                return false;
            })()
        ''')

        if clicked:
            _state["enroll_click_count"] = click_count + 1
            _state["enroll_last_click_at"] = time.time()
            debug.log(f"[GOLIVEASIA ENROLL] Clicked: {clicked} ({click_count + 1}/{CONST_GOLIVEASIA_ENROLL_MAX_CLICKS})")
            await asyncio.sleep(random.uniform(1.0, 2.0))
            return True
        else:
            debug.log("[GOLIVEASIA ENROLL] Proceed button not found")

    except Exception as exc:
        debug.log(f"[GOLIVEASIA ENROLL] Error: {str(exc)}")

    return False


async def nodriver_goliveasia_check_queue_status(tab, config_dict, force_show_debug=False):
    """Stage 11: Detect in-page/overlay queue indicators (non Queue-IT)."""
    debug = util.create_debug_logger(config_dict)

    try:
        result = await tab.evaluate('''
            (function() {
                const activeQueueKeywords = [
                    'in the queue',
                    'you are in the queue',
                    '\u6392\u968a',
                    '\u8acb\u7a0d\u5019',
                    'please do not leave this page',
                    'queue number',
                    'queue position',
                    'estimated wait',
                ];

                if (!document.body) {
                    return {
                        inQueue: false,
                        foundKeywords: [],
                        hasOverlay: false,
                        hasQueueDialog: false,
                        dialogText: '',
                        reason: 'document_not_ready'
                    };
                }

                const bodyText = document.body.textContent || '';
                const bodyLower = bodyText.toLowerCase();
                const hasQueueKeyword = activeQueueKeywords.some(keyword => bodyLower.includes(keyword));

                const overlayScrim = document.querySelector('[class*="overlay"], .v-overlay__scrim, .modal-backdrop');
                const hasOverlay = overlayScrim && (overlayScrim.style.opacity === '1' || overlayScrim.style.display !== 'none');

                const dialogText = (document.querySelector('[role="dialog"], .v-dialog, .modal')?.textContent || '').trim();
                const dialogLower = dialogText.toLowerCase();
                const hasQueueDialog = dialogText && (
                    activeQueueKeywords.some(keyword => dialogLower.includes(keyword)) ||
                    dialogText.indexOf('\u6392\u968a') !== -1 ||
                    dialogText.indexOf('\u8acb\u7a0d\u5019') !== -1
                );

                return {
                    inQueue: hasQueueKeyword || (hasOverlay && hasQueueDialog),
                    foundKeywords: hasQueueKeyword ? activeQueueKeywords.filter(k => bodyLower.includes(k)) : [],
                    hasOverlay: !!hasOverlay,
                    hasQueueDialog: !!hasQueueDialog,
                    dialogText: hasQueueDialog ? dialogText : ''
                };
            })()
        ''')

        result = util.parse_nodriver_result(result)
        if isinstance(result, dict):
            is_in_queue = result.get('inQueue', False)
            if is_in_queue and force_show_debug:
                debug.log('[GOLIVEASIA QUEUE] Queue status detected')
                if result.get('hasOverlay'):
                    debug.log('   Overlay scrim found')
                if result.get('hasQueueDialog'):
                    debug.log(f"   Dialog content: {result.get('dialogText', '')}")
                if result.get('foundKeywords'):
                    debug.log(f"   Keywords found: {result.get('foundKeywords')}")
            return is_in_queue

        return False

    except Exception as exc:
        debug.log(f"[GOLIVEASIA QUEUE] detection error: {exc}")
        return False


async def nodriver_goliveasia_handle_queue(tab, config_dict):
    """Stage 11: Handle ThaiTicketMajor waiting-room pages before the booking engine opens."""
    debug = util.create_debug_logger(config_dict)

    try:
        result = await tab.evaluate('''
            (function() {
                function isVisible(el) {
                    if (!el) return false;
                    var rect = el.getBoundingClientRect();
                    var style = window.getComputedStyle(el);
                    return rect.width > 0 && rect.height > 0 &&
                        style.display !== 'none' &&
                        style.visibility !== 'hidden' &&
                        style.opacity !== '0';
                }

                if (!document.body) {
                    return JSON.stringify({ action: 'document_not_ready' });
                }

                var bodyText = document.body.textContent || '';
                var bodyLower = bodyText.toLowerCase();

                var serverErrors = [
                    '500 internal server error',
                    '502 bad gateway',
                    '503 service unavailable',
                    '504 gateway timeout',
                    'bad gateway',
                    'service unavailable',
                    'gateway timeout'
                ];
                for (var e = 0; e < serverErrors.length; e++) {
                    if (bodyLower.indexOf(serverErrors[e]) !== -1) {
                        return JSON.stringify({ action: 'server_error', error: serverErrors[e] });
                    }
                }
                if (/^50[0234]\\b/.test(bodyLower.trim())) {
                    return JSON.stringify({ action: 'server_error', error: bodyLower.trim().substring(0, 32) });
                }

                if (
                    bodyLower.indexOf('verify you are human') !== -1 ||
                    bodyLower.indexOf('complete the challenge') !== -1 ||
                    bodyLower.indexOf('drag the slider') !== -1
                ) {
                    return JSON.stringify({ action: 'human_verification_required' });
                }

                function normalizedText(el) {
                    return (el.textContent || el.value || el.getAttribute('aria-label') || '').trim().toLowerCase();
                }

                function isJoinQueueText(text) {
                    return (
                        text.indexOf('join waiting room') !== -1 ||
                        text.indexOf('join the waiting room') !== -1 ||
                        text.indexOf('join queue') !== -1 ||
                        text.indexOf('join the queue') !== -1 ||
                        text.indexOf('enter queue') !== -1 ||
                        text.indexOf('enter the queue') !== -1
                    );
                }

                var buttons = document.querySelectorAll('button, a, [role="button"], input[type="button"], input[type="submit"]');
                for (var i = 0; i < buttons.length; i++) {
                    var buttonText = normalizedText(buttons[i]);
                    var dialog = buttons[i].closest('[role="dialog"], .modal, .v-dialog');
                    var dialogText = dialog ? (dialog.textContent || '').toLowerCase() : '';
                    var isStillHereDialog = (
                        dialogText.indexOf('still here') !== -1 ||
                        dialogText.indexOf("you're still waiting") !== -1 ||
                        dialogText.indexOf('you are still waiting') !== -1
                    );
                    if (isVisible(buttons[i]) && (
                        buttonText.indexOf("yes, i'm here") !== -1 ||
                        buttonText.indexOf('yes, i am here') !== -1 ||
                        buttonText === "i'm here" ||
                        buttonText === 'i am here' ||
                        (isStillHereDialog && buttonText.indexOf('yes') !== -1)
                    )) {
                        buttons[i].click();
                        return JSON.stringify({ action: 'confirmed_still_here' });
                    }
                    if (isVisible(buttons[i]) && isJoinQueueText(buttonText)) {
                        buttons[i].click();
                        return JSON.stringify({ action: 'joined_waiting_room', text: buttonText });
                    }
                }

                var queueIdMatch = bodyText.match(/Queue ID:\\s*([a-f0-9-]+)/i);
                if (queueIdMatch) {
                    return JSON.stringify({
                        action: bodyLower.indexOf('buying queue') !== -1 ? 'buying_queue_with_queue_id' : 'waiting_with_queue_id',
                        queueId: queueIdMatch[1]
                    });
                }

                if (bodyLower.indexOf('you are now in the entry zone') !== -1) {
                    return JSON.stringify({ action: 'entry_zone_waiting' });
                }

                return JSON.stringify({ action: 'waiting_room' });
            })()
        ''')

        data = json.loads(result) if result else {}
        action = data.get("action", "waiting_room")

        if action == "server_error":
            now = time.time()
            last_reload_at = _state.get("ttm_wait_server_error_reload_at", 0)
            if now - last_reload_at > 10:
                error = data.get("error", "server error")
                debug.log(f"[GOLIVEASIA QUEUE] ThaiTicketMajor gatekeeper returned {error}; reloading")
                _state["ttm_wait_server_error_reload_at"] = now
                await tab.reload()
            await asyncio.sleep(random.uniform(1.0, 2.0))
        elif action == "confirmed_still_here":
            now = time.time()
            last_confirm_logged = _state.get("ttm_wait_last_confirm_logged", 0)
            if now - last_confirm_logged > 30:
                debug.log("[GOLIVEASIA QUEUE] Confirmed still waiting in ThaiTicketMajor room")
                _state["ttm_wait_last_confirm_logged"] = now
            await asyncio.sleep(random.uniform(1.0, 2.0))
        elif action == "human_verification_required":
            await _notify_human_verification_required(tab, config_dict, debug)
            await asyncio.sleep(random.uniform(1.0, 2.0))
        elif action == "joined_waiting_room":
            if not _state.get("ttm_wait_join_logged", False):
                debug.log("[GOLIVEASIA QUEUE] Joined ThaiTicketMajor waiting room")
                _state["ttm_wait_join_logged"] = True
            await asyncio.sleep(random.uniform(1.0, 2.0))
        elif action in ("waiting_with_queue_id", "buying_queue_with_queue_id"):
            queue_id = data.get("queueId", "")
            last_queue_id = _state.get("ttm_wait_queue_id", "")
            queue_state = "buying queue" if action == "buying_queue_with_queue_id" else "waiting room"
            last_queue_state = _state.get("ttm_wait_queue_state", "")
            if queue_id and (queue_id != last_queue_id or queue_state != last_queue_state):
                debug.log(f"[GOLIVEASIA QUEUE] Waiting in ThaiTicketMajor {queue_state}; Queue ID: {queue_id}")
                _state["ttm_wait_queue_id"] = queue_id
                _state["ttm_wait_queue_state"] = queue_state
            await asyncio.sleep(random.uniform(1.0, 2.0))
        else:
            if not _state.get("ttm_wait_logged", False):
                debug.log(f"[GOLIVEASIA QUEUE] ThaiTicketMajor waiting room: {action}")
                _state["ttm_wait_logged"] = True
            await asyncio.sleep(random.uniform(1.0, 2.0))

        return False

    except Exception as exc:
        debug.log(f"[GOLIVEASIA QUEUE] ThaiTicketMajor waiting room error: {str(exc)}")
        return False


# ---------- Main router ----------

async def nodriver_goliveasia_main(tab, url, config_dict):
    """Stage 3: Go Live Asia main function — routes based on URL patterns.

    Handles two domains:
      - golive-asia.com: marketing site (event detail, login)
      - golive-asia.thaiticketmajor.com: booking engine (zones, seats, payment)
    """
    if not _state:
        _state.update({
            "fail_list": [],
            "last_activity": "",
            "purchase_logged": False,
        })

    debug = util.create_debug_logger(config_dict)
    now = time.time()
    last_logged_url = _state.get("last_logged_url", "")
    last_url_log_at = _state.get("last_url_log_at", 0)
    if url != last_logged_url or now - last_url_log_at > 30:
        debug.log(f"[GOLIVEASIA MAIN] URL: {url[:80]}...")
        _state["last_logged_url"] = url
        _state["last_url_log_at"] = now

    result = False

    if await _handle_goliveasia_pauses(tab, url, config_dict, debug):
        return False

    should_scan_ttm_page = _is_ttm_url(url)
    if should_scan_ttm_page and await nodriver_goliveasia_error_handler(tab, url, config_dict):
        return False

    if should_scan_ttm_page and await nodriver_goliveasia_verify(tab, config_dict):
        return False

    # ----- Queue handling -----
    try:
        url_lower = url.lower()
        if CONST_GOLIVEASIA_TTM_WAIT_DOMAIN in url_lower or CONST_GOLIVEASIA_TTM_GATEKEEPER_DOMAIN in url_lower:
            if _state.get("ttm_wait_enter_time") is None:
                _state["ttm_wait_enter_time"] = time.time()
            return await nodriver_goliveasia_handle_queue(tab, config_dict)
        else:
            if _state.get("ttm_wait_enter_time") is not None:
                elapsed = time.time() - _state["ttm_wait_enter_time"]
                debug.log(f"[GOLIVEASIA] ThaiTicketMajor waiting room passed (waited {elapsed:.1f}s)")
                _state["ttm_wait_enter_time"] = None

        # Queue-IT URL-based waiting room
        if 'queue-it.net' in url_lower:
            if _state.get("queue_it_enter_time") is None:
                _state["queue_it_enter_time"] = time.time()
                debug.log("[GOLIVEASIA] Queue-IT entered, waiting...")
            return False
        else:
            if _state.get("queue_it_enter_time") is not None:
                elapsed = time.time() - _state["queue_it_enter_time"]
                debug.log(f"[GOLIVEASIA] Queue-IT passed (waited {elapsed:.1f}s)")
                _state["queue_it_enter_time"] = None

        # In-page / overlay-based queue detection (similar to TicketPlus)
        try:
            url_lower = url.lower()
            should_scan_overlay_queue = (
                _is_ttm_booking_url(url) and
                'enroll.php' not in url_lower and
                'payment' not in url_lower and
                'checkout' not in url_lower
            ) or _state.get("goliveasia_overlay_queue_seen", False)
            if should_scan_overlay_queue:
                is_overlay_queue = await nodriver_goliveasia_check_queue_status(tab, config_dict)
                if is_overlay_queue:
                    _state["goliveasia_overlay_queue_seen"] = True
                    return False
                _state["goliveasia_overlay_queue_seen"] = False
        except Exception:
            # Non-fatal — continue routing if detection fails
            pass
    except Exception:
        # Keep processing even if queue checks throw
        pass

    try:
        # ===== Payment / success detection =====
        if '/payment' in url and CONST_GOLIVEASIA_TTM_DOMAIN not in url:
            # External payment gateway
            _notify_order_reached(config_dict, "[GOLIVEASIA] Payment page reached!")
            return True

        # ===== golive-asia.com pages =====
        if CONST_GOLIVEASIA_TTM_DOMAIN not in url:
            if '/login' in url:
                _state["buy_now_clicked"] = False
                result = await nodriver_goliveasia_login(tab, config_dict)

            elif '/event-detail/' in url or '/event/presale/' in url:
                _remember_event_url(url)
                _state["last_activity"] = url
                result = await nodriver_goliveasia_event_page(tab, config_dict)

            elif '/home' in url or url.endswith('.com/') or url.endswith('.com'):
                # Homepage — check if we should redirect to a specific event
                target_url = _state.pop("pending_event_url", "") or config_dict.get("homepage", "")
                if target_url and _is_event_or_sales_url(target_url):
                    debug.log(f"[GOLIVEASIA MAIN] Redirecting to event: {target_url[:60]}...")
                    await tab.get(target_url)
                    result = True

            return result

        # ===== golive-asia.thaiticketmajor.com pages =====
        _state["buy_now_clicked"] = False

        if 'verify.php' in url:
            # Access-code gate for presale/member/exclusive queue entry.
            result = await nodriver_goliveasia_order_access_code(tab, config_dict)

        elif 'verify_condition' in url:
            # Conditions page — accept T&Cs
            _state["fail_list"] = []
            _state["current_zone"] = ""
            result = await nodriver_goliveasia_ticket_agree(tab, config_dict)

        elif 'zones.php' in url:
            # Step 1/4: Zone/section selection
            _state["last_zones_url"] = url
            is_date_ready = await nodriver_goliveasia_date_auto_select(tab, config_dict)
            if is_date_ready:
                current_url = _get_current_url(tab)
                if current_url != url:
                    _state["last_zones_url"] = current_url
                    result = True
                else:
                    result = await nodriver_goliveasia_area_auto_select(tab, config_dict)
            else:
                result = False

        elif 'fixed.php' in url:
            # Step 2/4: Fixed/reserved seat selection
            result = await nodriver_goliveasia_seat_auto_select(tab, config_dict)

        elif 'festival.php' in url:
            # Step 2/4: Festival/standing — quantity selection
            result = await nodriver_goliveasia_assign_ticket_number(tab, config_dict)

        elif 'enroll.php' in url:
            # Attendee details — proceed to payment
            result = await nodriver_goliveasia_confirm_order(tab, config_dict)

        elif 'payment' in url or 'checkout' in url or 'confirm' in url:
            _notify_order_reached(config_dict, "[GOLIVEASIA] Payment/checkout page reached!")
            result = True

        else:
            debug.log(f"[GOLIVEASIA TTM] Unrecognized booking page: {url[:60]}...")

    except Exception as exc:
        debug.log(f"[GOLIVEASIA MAIN] Error: {str(exc)}")
        debug.log(traceback.format_exc())

    return result
