#!/usr/bin/env python3
"""
Cloud Petrolimex Auto-Sync for GitHub Pages + Supabase Demo.
Uses Python 3.11+ standard library only (no pip dependencies required).

Runs on GitHub Actions at 08:10, 12:10, 15:40, 18:40 Asia/Ho_Chi_Minh (ICT, UTC+7),
auto-publishes/updates Zone 1 prices into Supabase `fuel_app_state`, writes reconciliation
logs into `DB.price_sync_logs`, records unit/maintainer notifications in `DB.notifications`,
and optionally dispatches real SMTP emails if SMTP_HOST/SMTP_USER/SMTP_PASS secrets are set.
"""

from __future__ import annotations

import argparse
import base64
import copy
import html
import json
import os
import smtplib
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Ho_Chi_Minh")
PETROLIMEX_SOURCE_URL = "https://www.petrolimex.com.vn/transportation-services.html"
PETROLIMEX_API_URL = "https://www.petrolimex.com.vn/~apis/portals/cms.item/search"
SUPABASE_REST_URL = os.getenv("SUPABASE_URL", "https://ikyzknwwbkjnxasqvcuk.supabase.co/rest/v1").rstrip("/")
SUPABASE_API_KEY = os.getenv("SUPABASE_KEY", "sb_publishable_iuIr3LrOdKLC0qlP0RKz6g_KMAdPYGt")
STATE_ID = os.getenv("SUPABASE_STATE_ID", "default")
SYSTEM_ACTOR = "System (Petrolimex Auto-Sync)"
SYNC_GUARD_PCT = 0.30

PETROLIMEX_OIL_MAP = {
    "e10ron95-v": "e10r95m5",
    "e5ron92-ii": "e5r92m2",
    "do0.001s-v": "d001m5",
    "do0.05s-ii": "d005m2",
    "2-kkerosene": "ko",
}

ENGLISH_OIL_NAMES = {
    "e10r95m5": "E10 RON 95-V Gasoline",
    "e5r92m2": "E5 RON 92-II Gasoline",
    "d001m5": "Diesel Oil DO 0.001S-V",
    "d005m2": "Diesel Oil DO 0.05S-II",
    "r95m5": "RON 95-V Gasoline",
    "r95m3": "RON 95-III Gasoline",
    "ko": "Kerosene 2-K",
    "fo35": "Fuel Oil (Mazut) 3.5S",
}


def en_oil_name(oil_code: str, fallback: str | None = None) -> str:
    return ENGLISH_OIL_NAMES.get(oil_code, fallback or oil_code)

FEED_QUERY = {
    "FilterBy": {
        "And": [
            {"SystemID": {"Equals": "6783dc1271ff449e95b74a9520964169"}},
            {"RepositoryID": {"Equals": "a95451e23b474fe5886bfb7cf843f53c"}},
            {"RepositoryEntityID": {"Equals": "3801378fe1e045b1afa10de7c5776124"}},
            {"Status": {"Equals": "Published"}},
        ]
    },
    "SortBy": {"LastModified": "Descending"},
    "Pagination": {"TotalRecords": -1, "TotalPages": 0, "PageSize": 0, "PageNumber": 0},
}


def sb_headers() -> dict[str, str]:
    h = {"apikey": SUPABASE_API_KEY, "Content-Type": "application/json"}
    if SUPABASE_API_KEY.startswith("eyJ"):
        h["Authorization"] = f"Bearer {SUPABASE_API_KEY}"
    return h


def pull_state() -> tuple[dict, int]:
    url = f"{SUPABASE_REST_URL}/fuel_app_state?id=eq.{urllib.parse.quote(STATE_ID)}&select=id,state,version,updated_by,updated_at"
    req = urllib.request.Request(url, headers=sb_headers(), method="GET")
    with urllib.request.urlopen(req, timeout=20) as resp:
        rows = json.loads(resp.read().decode("utf-8"))
    if not rows or not isinstance(rows[0], dict) or not rows[0].get("state"):
        raise RuntimeError("Supabase fuel_app_state has no initialized state row.")
    return rows[0]["state"], int(rows[0].get("version") or 1)


def save_state(db: dict, expected_version: int, actor: str, action: str) -> dict:
    url = f"{SUPABASE_REST_URL}/rpc/save_fuel_state"
    body = json.dumps(
        {
            "p_id": STATE_ID,
            "p_state": db,
            "p_expected_version": expected_version,
            "p_actor": actor,
            "p_action": action,
            "p_force": False,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=sb_headers(), method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def normalize_title(s: str | None) -> str:
    return "".join(str(s or "").lower().split()).replace(",", ".")


def fetch_petrolimex() -> list[dict]:
    raw_q = json.dumps(FEED_QUERY, separators=(",", ":")).encode("utf-8")
    tok = base64.urlsafe_b64encode(raw_q).decode("ascii").rstrip("=")
    url = f"{PETROLIMEX_API_URL}?x-request={tok}"
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "ChingLuh-FuelPrice-Sync/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    objs = data.get("Objects") if isinstance(data, dict) else None
    if not objs:
        raise RuntimeError("Petrolimex feed returned no price items.")
    out: list[dict] = []
    for o in objs:
        en_title = o.get("EnglishTitle") or o.get("Title")
        lm_str = None
        if o.get("LastModified"):
            try:
                dt = datetime.fromisoformat(str(o["LastModified"]).replace("Z", "+00:00"))
                lm_str = dt.astimezone(TZ).replace(tzinfo=None).isoformat(timespec="seconds")
            except ValueError:
                lm_str = None
        out.append(
            {
                "title": o.get("Title"),
                "en_title": en_title,
                "oil_code": PETROLIMEX_OIL_MAP.get(normalize_title(en_title)),
                "zone1": float(o.get("Zone1Price") or 0),
                "zone2": float(o.get("Zone2Price") or 0),
                "last_modified": lm_str,
                "order": int(o.get("DIsplayOrder", o.get("OrderIndex", 0)) or 0),
            }
        )
    out.sort(key=lambda x: x["order"])
    return out


def effective_contract_price(c: dict, on_date: str) -> float:
    price = float(c["base_price"])
    adjs = [
        a
        for a in (c.get("adjustments") or [])
        if not a.get("is_void") and a["effective_date"] <= on_date
    ]
    adjs.sort(key=lambda a: (a["effective_date"], a.get("adjustment_id", 0)))
    if adjs:
        price = float(adjs[-1]["new_price"])
    return price


def pct_matches_dir(pct: float, thr: float, direction: str) -> bool:
    if direction == "up":
        return pct >= thr
    if direction == "down":
        return pct <= -thr
    return abs(pct) >= thr


def eval_contract_streak(db: dict, contract: dict, thr: float, direction: str, as_of_date: str) -> dict:
    oc = contract["oil_code"]
    pub_dates = sorted(
        dt
        for dt, hdr in (db.get("daily_prices") or {}).items()
        if dt <= as_of_date and hdr.get("is_published") and (hdr.get("items") or {}).get(oc) is not None
    )
    if not pub_dates:
        return {"streak": 0, "streak_days": [], "latest_date": None}
    streak = 0
    streak_days: list[dict] = []
    for dt in reversed(pub_dates):
        if dt < contract["start_date"] or dt > contract["end_date"]:
            break
        posted = float(db["daily_prices"][dt]["items"][oc])
        base = effective_contract_price(contract, dt)
        if base <= 0:
            break
        pct = round((posted - base) / base, 4)
        if pct_matches_dir(pct, thr, direction):
            streak += 1
            streak_days.append({"date": dt, "price": posted, "base": base, "pct": pct})
        else:
            break
    streak_days.reverse()
    return {"streak": streak, "streak_days": streak_days, "latest_date": pub_dates[-1]}


def render_email_html(subject: str, alert_level: str, body: str) -> str:
    hdr_colors = {
        "info": ("#dcecf6", "#0b5d8f"),
        "warn": ("#fbecc8", "#8a5a00"),
        "bad": ("#fbe0dd", "#b3261e"),
    }
    bg_h, fg_h = hdr_colors.get(alert_level, hdr_colors["info"])
    rows_html: list[str] = []
    in_meta = False
    for idx, line in enumerate(body.splitlines()):
        trimmed = line.strip()
        if trimmed.startswith("===") or trimmed.startswith("---"):
            if in_meta:
                rows_html.append("</table>")
                in_meta = False
            elif trimmed.startswith("---"):
                rows_html.append('<hr style="border:none;border-top:1px solid #e2e8f0;margin:12px 0;">')
            continue
        if (
            ":" in line
            and not line.startswith((" ", "-", "["))
            and not (len(trimmed) > 2 and trimmed[0].isdigit() and ". " in trimmed[:5])
            and idx < 10
        ):
            k, v = line.split(":", 1)
            if not in_meta:
                rows_html.append('<table style="width:100%;border-collapse:collapse;margin-bottom:14px;background:#f7f9fb;border:1px solid #e2e8f0;">')
                in_meta = True
            rows_html.append(
                f'<tr><td style="padding:6px 12px;border-bottom:1px solid #e8edf2;width:150px;color:#5c6b7a;font-weight:600;white-space:nowrap;">{html.escape(k.strip())}</td>'
                f'<td style="padding:6px 12px;border-bottom:1px solid #e8edf2;">{html.escape(v.strip())}</td></tr>'
            )
            continue
        if in_meta:
            rows_html.append("</table>")
            in_meta = False
        if trimmed.startswith("[HIGH"):
            rows_html.append(f'<div style="margin:12px 0 6px;padding:6px 10px;background:#fdf2f1;border-left:3px solid #b3261e;font-weight:700;color:#8f1d17;">{html.escape(trimmed)}</div>')
        elif trimmed.startswith("[LOW"):
            rows_html.append(f'<div style="margin:12px 0 6px;padding:6px 10px;background:#eff6ff;border-left:3px solid #1d4ed8;font-weight:700;color:#1e40af;">{html.escape(trimmed)}</div>')
        elif trimmed and trimmed[0].isdigit() and ". " in trimmed[:5]:
            rows_html.append(f'<div style="margin:12px 0 6px;padding:6px 10px;background:#f3f6fa;border-left:3px solid #0b5d8f;font-weight:700;">{html.escape(trimmed)}</div>')
        elif trimmed:
            rows_html.append(f'<div style="margin:2px 0;white-space:pre-wrap;font-family:Consolas,Menlo,Monaco,monospace;font-size:12.5px;">{html.escape(line)}</div>')
        else:
            rows_html.append('<div style="height:6px;"></div>')
    if in_meta:
        rows_html.append("</table>")
    return (
        '<!doctype html><html><body style="font-family:Inter,Segoe UI,Arial,sans-serif;color:#16222e;background:#f3f5f7;margin:0;padding:24px 12px;">'
        '<div style="max-width:720px;margin:0 auto;background:#ffffff;border:1px solid #d5dce3;border-radius:10px;overflow:hidden;">'
        f'<div style="padding:16px 22px;font-weight:700;font-size:16px;background:{bg_h};color:{fg_h};">{html.escape(subject)}</div>'
        f'<div style="padding:18px 22px;font-size:13.5px;line-height:1.65;">{"".join(rows_html)}</div>'
        '<div style="padding:12px 22px;font-size:12px;color:#5c6b7a;background:#fafbfc;border-top:1px solid #eaeef2;">Ching Luh · Fuel Price &amp; Contract Comparison System (Automated Email Notification)</div>'
        '</div></body></html>'
    )


def send_smtp_email(to: list[str], subject: str, body: str, alert_level: str = "info") -> str:
    host = os.getenv("SMTP_HOST", "").strip()
    if not host:
        return "SENT"
    port = int(os.getenv("SMTP_PORT", "587") or "587")
    user = os.getenv("SMTP_USER", "").strip()
    password = os.getenv("SMTP_PASS", "").strip()
    sender = os.getenv("SMTP_FROM", "").strip() or user or "fuel-price-noreply@chingluh.com"

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(to)
    msg.set_content(body)
    msg.add_alternative(render_email_html(subject, alert_level, body), subtype="html")

    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=15) as srv:
                if user and password:
                    srv.login(user, password)
                srv.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=15) as srv:
                srv.ehlo()
                try:
                    srv.starttls()
                    srv.ehlo()
                except smtplib.SMTPException:
                    pass
                if user and password:
                    srv.login(user, password)
                srv.send_message(msg)
        return "SENT"
    except Exception as exc:
        print(f"[WARN] SMTP dispatch failed ({to}): {exc}", file=sys.stderr)
        return "FAILED"


def add_audit(db: dict, scope: str, action: str, ref: str, detail: str, actor: str, reason: str | None, now_str: str) -> None:
    db.setdefault("seq", {}).setdefault("log", 1)
    lid = db["seq"]["log"]
    db["seq"]["log"] = lid + 1
    db.setdefault("audit_logs", []).insert(
        0,
        {
            "log_id": lid,
            "audit_scope": scope,
            "action_type": action,
            "target_ref": ref,
            "detail_text": detail,
            "reason": reason,
            "acted_by": actor,
            "acted_at": now_str,
        },
    )


def add_notif(db: dict, kind: str, level: str, price_date: str, unit_id: str | None, recipients: list[str], subject: str, body: str, now_str: str) -> None:
    db.setdefault("seq", {}).setdefault("notify", 1)
    nid = db["seq"]["notify"]
    db["seq"]["notify"] = nid + 1
    status = send_smtp_email(recipients, subject, body, level) if recipients else "SENT"
    db.setdefault("notifications", []).insert(
        0,
        {
            "notify_id": nid,
            "notify_kind": kind,
            "alert_level": level,
            "price_date": price_date,
            "unit_id": unit_id,
            "recipients": recipients,
            "subject": subject,
            "body_text": body,
            "send_status": status,
            "created_at": now_str,
        },
    )


def apply_sync_to_state(db: dict, now_dt: datetime, trigger: str) -> tuple[dict, dict]:
    db = copy.deepcopy(db)
    db.setdefault("price_sync_logs", [])
    db.setdefault("seq", {}).setdefault("sync", 1)
    d = now_dt.date().isoformat()
    run_at = now_dt.strftime("%Y-%m-%dT%H:%M:%S")

    sync_id = db["seq"]["sync"]
    db["seq"]["sync"] = sync_id + 1
    entry = {
        "sync_id": sync_id,
        "run_at": run_at,
        "trigger": trigger,
        "triggered_by": SYSTEM_ACTOR,
        "price_date": d,
        "status": "no_change",
        "source_url": PETROLIMEX_SOURCE_URL,
        "source_updated_at": None,
        "official": [],
        "changes": [],
        "skipped": [],
        "system_after": {},
        "notified_units": 0,
        "message": None,
    }
    maintainer_emails = [u["email"] for u in db.get("users", []) if u.get("role") == "maintainer" and u.get("email")]
    oils_by_code = {o["oil_code"]: o for o in db.get("oils", []) if o.get("is_active")}

    try:
        official = fetch_petrolimex()
        entry["official"] = official
        mods = sorted(o["last_modified"] for o in official if o.get("last_modified"))
        entry["source_updated_at"] = mods[-1] if mods else None

        daily_prices = db.setdefault("daily_prices", {})
        hdr = daily_prices.get(d)
        published = bool(hdr and hdr.get("is_published"))
        if published:
            base_map = dict(hdr.get("items") or {})
        else:
            prior_dates = sorted(k for k in daily_prices if k < d)
            base_map = dict(daily_prices[prior_dates[-1]].get("items") or {}) if prior_dates else {}

        new_map = dict(base_map)
        for o in official:
            oc = o.get("oil_code")
            if not oc or oc not in oils_by_code:
                o["oil_code"] = None
                continue
            np_val = round(float(o["zone1"]), 2)
            if np_val <= 0:
                entry["skipped"].append({"oil_code": oc, "reason": "invalid_price", "official_price": np_val})
                continue
            op_val = float(base_map[oc]) if oc in base_map and base_map[oc] is not None else None
            if op_val is not None and op_val > 0 and abs(np_val - op_val) / op_val > SYNC_GUARD_PCT:
                entry["skipped"].append({"oil_code": oc, "reason": "guard_exceeded", "old_price": op_val, "official_price": np_val})
                continue
            if op_val is None or op_val != np_val:
                entry["changes"].append(
                    {
                        "oil_code": oc,
                        "oil_name": en_oil_name(oc, oils_by_code[oc]["oil_name"]),
                        "old_price": op_val,
                        "new_price": np_val,
                        "diff": round(np_val - op_val, 2) if op_val is not None else None,
                        "pct": round((np_val - op_val) / op_val, 4) if op_val else None,
                    }
                )
                new_map[oc] = np_val

        if not published:
            if not new_map:
                raise RuntimeError("No official or previous prices available to publish.")
            prior_pub_dates = sorted(k for k in daily_prices if k < d and daily_prices[k].get("is_published"))
            if prior_pub_dates:
                prior_pub_map = daily_prices[prior_pub_dates[-1]].get("items") or {}
                changed_oil_codes = {
                    oc for oc, val in new_map.items()
                    if oc not in prior_pub_map or float(prior_pub_map[oc]) != float(val)
                }
            else:
                changed_oil_codes = set(new_map.keys())
            daily_prices[d] = {
                "price_date": d,
                "region": "Vùng 1",
                "is_published": True,
                "published_by": SYSTEM_ACTOR,
                "published_at": run_at,
                "items": new_map,
            }
            add_audit(
                db,
                "price",
                "發布牌告價",
                d,
                "; ".join(
                    f"{en_oil_name(oc, oils_by_code[oc]['oil_name'])}: {new_map[oc]:,.0f}"
                    for oc in sorted(new_map.keys())
                    if oc in oils_by_code
                )
                or f"Auto-published {len(new_map)} oil prices.",
                SYSTEM_ACTOR,
                "Petrolimex official Zone 1 auto-sync",
                run_at,
            )
            notified_count = 0
            for u in db.get("units", []):
                recs = u.get("recipients") or []
                if not recs:
                    continue
                if u.get("notify_mode") == "custom_threshold":
                    req_days = max(1, int(u.get("alert_consecutive_days") or 1))
                    direction = u.get("alert_direction") or "both"
                    rep = u.get("alert_repeat_mode") or "once_per_streak"
                    rules = u.get("alert_oil_rules") or {}
                    active_cons = sorted(
                        (
                            c
                            for c in db.get("contracts", [])
                            if not c.get("is_void") and c["unit_id"] == u["unit_id"] and c["start_date"] <= d <= c["end_date"]
                        ),
                        key=lambda c: (c["oil_code"], c["contract_id"]),
                    )
                    blocks = []
                    saw_high = False
                    saw_low = False
                    for c in active_cons:
                        raw_cfg = rules.get(c["oil_code"])
                        tp = float(raw_cfg.get("threshold_pct") if isinstance(raw_cfg, dict) else (raw_cfg or u.get("threshold_pct") or 0.1))
                        ev = eval_contract_streak(db, c, tp, direction, d)
                        if ev["latest_date"] != d:
                            continue
                        should_fire = ev["streak"] >= req_days if rep == "daily" else ev["streak"] == req_days
                        if not should_fire:
                            continue
                        last_day = ev["streak_days"][-1] if ev["streak_days"] else None
                        is_high = (last_day is not None and last_day["pct"] >= 0) or direction == "up"
                        if is_high:
                            saw_high = True
                            tag = "[HIGH ▲]"
                            rule_dir = f">= +{tp * 100:.1f}%"
                        else:
                            saw_low = True
                            tag = "[LOW ▼]"
                            rule_dir = f"<= -{tp * 100:.1f}%"
                        oil_name = en_oil_name(c["oil_code"], oils_by_code.get(c["oil_code"], {}).get("oil_name"))
                        latest_base = effective_contract_price(c, d)
                        blocks.append(f"{tag} {oil_name} | Vendor: {c['vendor_name']} ({c['contract_id']})")
                        blocks.append(f"  Contract Price : {latest_base:,.2f} VND")
                        blocks.append(f"  Alert Rule     : {rule_dir} | Streak: {ev['streak']}d (Required: {req_days}d)")
                        blocks.append("  Daily Details  :")
                        for x in ev["streak_days"][-req_days:]:
                            blocks.append(f"    - {x['date']} : Posted {x['price']:,.0f} vs Contract {x['base']:,.0f} ({x['pct'] * 100:+.1f}%)")
                        blocks.append("")
                    if not blocks:
                        continue
                    alert_level = "info" if (saw_low and not saw_high) else "bad"
                    tag_title = "HIGH & LOW" if (saw_high and saw_low) else ("TOO LOW" if saw_low else "TOO HIGH")
                    dir_label = "Upward (>= +%)" if direction == "up" else ("Downward (<= -%)" if direction == "down" else "Both Directions (±%)")
                    subj = f"[Fuel Price Alert - {tag_title}] {u['unit_name']} ({d})"
                    body = "\n".join(
                        [
                            f"Unit           : {u['unit_name']}",
                            f"Price Date     : {d}",
                            "Rule Basis     : Latest Contract Price vs Daily Posted Price",
                            f"Direction      : {dir_label}",
                            f"Trigger Days   : {req_days} consecutive day(s)",
                            "------------------------------------------------------------",
                            *blocks,
                            "------------------------------------------------------------",
                            "Please sign in to the Fuel Price System to review details.",
                        ]
                    )
                    add_notif(db, "publish", alert_level, d, u["unit_id"], recs, subj, body, run_at)
                    notified_count += 1
                else:
                    bound_set = set(u.get("bound_oil_codes") or [])
                    if not (changed_oil_codes & bound_set):
                        continue
                    active_cons = sorted(
                        (
                            c
                            for c in db.get("contracts", [])
                            if not c.get("is_void") and c["unit_id"] == u["unit_id"] and c["start_date"] <= d <= c["end_date"]
                        ),
                        key=lambda c: (c["oil_code"], c["contract_id"]),
                    )
                    thr = float(u.get("threshold_pct") or 0.1)
                    high_cnt = low_cnt = 0
                    row_lines: list[str] = []
                    for idx, c in enumerate(active_cons, start=1):
                        p_val = float(new_map[c["oil_code"]]) if c["oil_code"] in new_map else None
                        base_val = effective_contract_price(c, d)
                        pct_val = (p_val - base_val) / base_val if (p_val is not None and base_val > 0) else None
                        st_txt = "OK"
                        if p_val is None:
                            st_txt = "NO POSTED PRICE"
                        elif pct_val is not None and abs(pct_val) > thr:
                            if pct_val >= 0:
                                high_cnt += 1
                                st_txt = "OVER THRESHOLD - TOO HIGH ▲"
                            else:
                                low_cnt += 1
                                st_txt = "OVER THRESHOLD - TOO LOW ▼"
                        oil_name = en_oil_name(c["oil_code"], oils_by_code.get(c["oil_code"], {}).get("oil_name"))
                        row_lines.append(f"{idx}. {oil_name} | Vendor: {c['vendor_name']}")
                        p_txt = f"{p_val:,.2f}" if p_val is not None else "—"
                        pct_txt = f"{pct_val * 100:+.1f}%" if pct_val is not None else "—"
                        row_lines.append(f"   Posted: {p_txt} | Contract: {base_val:,.2f} | Change: {pct_txt} | [{st_txt}]")
                    has_over = (high_cnt + low_cnt) > 0
                    alert_level = ("bad" if high_cnt > 0 else "info") if has_over else "info"
                    tag_title = "HIGH & LOW" if (high_cnt and low_cnt) else ("TOO LOW" if low_cnt else "TOO HIGH")
                    subj = f"[Fuel Price Alert - {tag_title}] {u['unit_name']} ({d})" if has_over else f"[Fuel Price Published] {u['unit_name']} ({d})"
                    body = "\n".join(
                        [
                            f"Unit            : {u['unit_name']}",
                            f"Price Date      : {d}",
                            f"Alert Threshold : ±{thr * 100:.1f}%",
                            "------------------------------------------------------------",
                            *(row_lines or ["No active contracts for this date."]),
                            "------------------------------------------------------------",
                            "Please sign in to the Fuel Price System to view full charts.",
                        ]
                    )
                    add_notif(db, "publish", alert_level, d, u["unit_id"], recs, subj, body, run_at)
                    notified_count += 1
            entry["status"] = "published"
            entry["notified_units"] = notified_count

        elif entry["changes"]:
            changed_map = {c["oil_code"]: c for c in entry["changes"]}
            diffs = [
                f"{c['oil_name']}: {f'{c['old_price']:,.0f}' if c['old_price'] is not None else 'NULL'} -> {c['new_price']:,.0f}"
                for c in entry["changes"]
            ]
            for c in entry["changes"]:
                hdr.setdefault("items", {})[c["oil_code"]] = c["new_price"]
            reason = f"Petrolimex official Zone 1 auto-sync update ({run_at[:16].replace('T', ' ')})"
            add_audit(db, "price", "修改已發布價格", d, "; ".join(diffs), SYSTEM_ACTOR, reason, run_at)
            impacted = [u for u in db.get("units", []) if any(oc in changed_map for oc in (u.get("bound_oil_codes") or []))]
            for u in impacted:
                recs = u.get("recipients") or []
                if not recs:
                    continue
                thr = float(u.get("threshold_pct") or 0.1)
                cons = [
                    c
                    for c in db.get("contracts", [])
                    if not c.get("is_void") and c["unit_id"] == u["unit_id"] and c["start_date"] <= d <= c["end_date"] and c["oil_code"] in changed_map
                ]
                lines = [
                    f"Unit        : {u['unit_name']}",
                    f"Price Date  : {d}",
                    f"Updated By  : {SYSTEM_ACTOR}",
                    f"Reason      : {reason}",
                    "------------------------------------------------------------",
                ]
                has_over = False
                for idx, con in enumerate(cons, start=1):
                    chg = changed_map[con["oil_code"]]
                    base_val = effective_contract_price(con, d)
                    pct_val = (chg["new_price"] - base_val) / base_val if base_val > 0 else None
                    st_txt = "OK"
                    if pct_val is not None and abs(pct_val) > thr:
                        has_over = True
                        st_txt = "OVER THRESHOLD - TOO HIGH ▲" if pct_val >= 0 else "OVER THRESHOLD - TOO LOW ▼"
                    old_s = f"{chg['old_price']:,.2f}" if chg["old_price"] is not None else "—"
                    diff_s = f" ({chg['diff']:+,.0f} / {chg['pct'] * 100:+.1f}%)" if chg.get("pct") is not None else ""
                    pct_s = f"{pct_val * 100:+.1f}%" if pct_val is not None else "—"
                    lines.append(f"{idx}. {chg['oil_name']} | Vendor: {con['vendor_name']}")
                    lines.append(f"   Posted Price : {old_s} -> {chg['new_price']:,.2f}{diff_s}")
                    lines.append(f"   vs Contract  : {base_val:,.2f} | Change: {pct_s} | [{st_txt}]")
                lines.extend(["------------------------------------------------------------", "Only fuel items bound to your unit are listed above."])
                subj = f"[Fuel Price Correction] {u['unit_name']} ({d})"
                add_notif(db, "correction", "bad" if has_over else "warn", d, u["unit_id"], recs, subj, "\n".join(lines), run_at)
            entry["status"] = "changed"
            entry["notified_units"] = len([u for u in impacted if u.get("recipients")])

        if entry["skipped"]:
            entry["message"] = "Guard skipped: " + ", ".join(f"{s['oil_code']}({s['reason']})" for s in entry["skipped"])

        if entry["changes"] and maintainer_emails:
            lines = [
                f"Price Date       : {d}",
                f"Official Source  : {PETROLIMEX_SOURCE_URL}",
                f"Official Updated : {(entry['source_updated_at'] or '—').replace('T', ' ')}",
                f"Notified Units   : {entry['notified_units']}",
                "------------------------------------------------------------",
            ]
            for idx, c in enumerate(entry["changes"], start=1):
                old_s = f"{c['old_price']:,.0f}" if c["old_price"] is not None else "—"
                diff_s = f"{c['diff']:+,.0f}" if c.get("diff") is not None else "—"
                pct_s = f"{c['pct'] * 100:+.1f}%" if c.get("pct") is not None else "—"
                lines.append(f"{idx}. {c['oil_name']} ({c['oil_code']})")
                lines.append(f"   Price : {old_s} -> {c['new_price']:,.0f} ({diff_s} / {pct_s})")
            add_notif(
                db,
                "autosync",
                "info",
                d,
                None,
                maintainer_emails,
                f"[Petrolimex Auto-Sync] {d}: {len(entry['changes'])} Fuel Price Change(s)",
                "\n".join(lines),
                run_at,
            )
    except Exception as exc:
        entry["status"] = "failed"
        entry["changes"] = []
        entry["message"] = str(exc)[:1000]
        if maintainer_emails:
            add_notif(
                db,
                "autosync",
                "warn",
                d,
                None,
                maintainer_emails,
                f"[Petrolimex Auto-Sync Failed] {d}",
                "\n".join(
                    [
                        f"Run Time : {run_at.replace('T', ' ')}",
                        f"Source   : {PETROLIMEX_SOURCE_URL}",
                        f"Error    : {entry['message']}",
                        "------------------------------------------------------------",
                        "The system will retry at the next scheduled time. If this issue persists, please publish manually.",
                    ]
                ),
                run_at,
            )

    after_items = (db.get("daily_prices") or {}).get(d, {}).get("items") or {}
    entry["system_after"] = dict(after_items)
    db["price_sync_logs"].insert(0, entry)
    if len(db["price_sync_logs"]) > 500:
        db["price_sync_logs"] = db["price_sync_logs"][:500]
    return db, entry


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="Do not write back to Supabase")
    parser.add_argument("--trigger", default=os.getenv("SYNC_TRIGGER", "schedule"))
    args = parser.parse_args()

    now_dt = datetime.now(TZ)
    for attempt in range(3):
        base_db, version = pull_state()
        new_db, entry = apply_sync_to_state(base_db, now_dt, args.trigger)
        print(
            f"[SYNC] status={entry['status']} date={entry['price_date']} "
            f"changes={len(entry['changes'])} notified_units={entry['notified_units']} msg={entry.get('message') or '-'}"
        )
        if args.dry_run:
            print("[DRY-RUN] Skipped Supabase write.")
            return
        res = save_state(new_db, version, SYSTEM_ACTOR, f"petrolimex_sync:{entry['status']}:{entry['price_date']}")
        if res.get("conflict"):
            print(f"[INFO] Optimistic lock conflict on v{version}, retrying ({attempt + 1}/3)...")
            continue
        print(f"[OK] Saved Supabase state v{res.get('version')} ({entry['status']}).")
        if entry["status"] == "failed":
            sys.exit(1)
        return
    raise RuntimeError("Exceeded max optimistic lock retries saving Supabase state.")


if __name__ == "__main__":
    main()
