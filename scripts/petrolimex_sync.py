#!/usr/bin/env python3
"""
Cloud Petrolimex Auto-Sync for GitHub Pages + Supabase Demo.
Uses Python 3.11+ standard library only (no pip dependencies required).

Runs on GitHub Actions at 08:00, 12:00, 15:30, 18:30 Asia/Ho_Chi_Minh (ICT, UTC+7),
auto-publishes/updates Zone 1 prices into Supabase `fuel_app_state`, writes reconciliation
logs into `DB.price_sync_logs`, records unit/maintainer notifications in `DB.notifications`,
and optionally dispatches real SMTP emails if SMTP_HOST/SMTP_USER/SMTP_PASS secrets are set.
"""

from __future__ import annotations

import argparse
import base64
import copy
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


def send_smtp_email(to: list[str], subject: str, body: str) -> str:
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
    status = send_smtp_email(recipients, subject, body) if recipients else "SENT"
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
                        "oil_name": oils_by_code[oc]["oil_name"],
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
                f"Auto-published {len(new_map)} oil prices from Petrolimex official feed.",
                SYSTEM_ACTOR,
                "Petrolimex 官方牌告價自動同步 (Auto-sync)",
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
                    for c in active_cons:
                        raw_cfg = rules.get(c["oil_code"])
                        tp = float(raw_cfg.get("threshold_pct") if isinstance(raw_cfg, dict) else (raw_cfg or u.get("threshold_pct") or 0.1))
                        ev = eval_contract_streak(db, c, tp, direction, d)
                        if ev["latest_date"] != d:
                            continue
                        should_fire = ev["streak"] >= req_days if rep == "daily" else ev["streak"] == req_days
                        if not should_fire:
                            continue
                        oil_name = oils_by_code.get(c["oil_code"], {}).get("oil_name", c["oil_code"])
                        latest_base = effective_contract_price(c, d)
                        dir_txt = "+" if direction == "up" else ("-" if direction == "down" else "±")
                        day_list = ", ".join(
                            f"{x['date']}: {x['price']:,.0f} vs {x['base']:,.0f} ({x['pct'] * 100:+.1f}%)"
                            for x in ev["streak_days"][-req_days:]
                        )
                        blocks.append(
                            f"- {oil_name} | {c['vendor_name']} ({c['contract_id']}) | Latest Contract Price: {latest_base:,.0f} | "
                            f"Rule: {dir_txt}{tp * 100:.1f}% × {req_days}d (Streak: {ev['streak']}d)\n  Days: {day_list}"
                        )
                    if not blocks:
                        continue
                    subj = f"【油價漲幅警示】{u['unit_name']} {d} 有合約達到門檻"
                    body = (
                        f"Unit: {u['unit_name']}\nDate: {d}\n"
                        f"Alert Rule: Latest Contract Price vs Daily Posted ({direction.upper()}, {req_days} consecutive day(s))\n\n"
                        + "\n".join(blocks)
                    )
                    add_notif(db, "publish", "bad", d, u["unit_id"], recs, subj, body, run_at)
                    notified_count += 1
                else:
                    subj = f"【油價發布通知】{u['unit_name']} {d}"
                    body = f"已發布 {d} 最新油品牌告價，請登入查看比對結果。"
                    add_notif(db, "publish", "info", d, u["unit_id"], recs, subj, body, run_at)
                    notified_count += 1
            entry["status"] = "published"
            entry["notified_units"] = notified_count

        elif entry["changes"]:
            changed_codes = {c["oil_code"] for c in entry["changes"]}
            diffs = []
            for c in entry["changes"]:
                oc = c["oil_code"]
                old_s = f"{c['old_price']:,.2f}" if c["old_price"] is not None else "NULL"
                diffs.append(f"{oc}: {old_s} -> {c['new_price']:,.2f}")
                hdr.setdefault("items", {})[oc] = c["new_price"]
            reason = f"Petrolimex 官方牌告價自動同步更新 (Auto-sync {run_at[:16].replace('T', ' ')})"
            add_audit(db, "price", "修改已發布價格", d, "; ".join(diffs), SYSTEM_ACTOR, reason, run_at)
            impacted = [u for u in db.get("units", []) if any(oc in changed_codes for oc in (u.get("bound_oil_codes") or []))]
            for u in impacted:
                recs = u.get("recipients") or []
                if not recs:
                    continue
                unit_diffs = [
                    f"{c['oil_name']}: {c['old_price'] if c['old_price'] is not None else 'NULL'} -> {c['new_price']}"
                    for c in entry["changes"]
                    if c["oil_code"] in (u.get("bound_oil_codes") or [])
                ]
                subj = f"【油價更正】{u['unit_name']} {d}"
                body = f"原因：{reason}\n異動：{'; '.join(unit_diffs)}"
                add_notif(db, "correction", "warn", d, u["unit_id"], recs, subj, body, run_at)
            entry["status"] = "changed"
            entry["notified_units"] = len([u for u in impacted if u.get("recipients")])

        if entry["skipped"]:
            entry["message"] = "Guard skipped: " + ", ".join(f"{s['oil_code']}({s['reason']})" for s in entry["skipped"])

        if entry["changes"] and maintainer_emails:
            lines = [
                f"日期 Date: {d}",
                f"來源 Source: {PETROLIMEX_SOURCE_URL}",
                f"官方更新時間 Official updated: {(entry['source_updated_at'] or '—').replace('T', ' ')}",
                "",
            ]
            for c in entry["changes"]:
                old_s = f"{c['old_price']:,.0f}" if c["old_price"] is not None else "—"
                pct_s = f" ({c['pct'] * 100:+.1f}%)" if c["pct"] is not None else ""
                lines.append(f"- {c['oil_name']} ({c['oil_code']}): {old_s} -> {c['new_price']:,.0f}{pct_s}")
            lines.extend(["", f"已通知單位數 Notified units: {entry['notified_units']}"])
            add_notif(
                db,
                "autosync",
                "info",
                d,
                None,
                maintainer_emails,
                f"【Petrolimex 油價自動更新】{d} 共 {len(entry['changes'])} 項油品單價異動",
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
                f"【Petrolimex 油價自動同步失敗】{d}",
                f"時間 Time: {run_at.replace('T', ' ')}\n錯誤 Error: {entry['message']}\n系統將於下一個排程時段自動重試；若持續失敗請改由油價維護員手動維護並發布。",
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
