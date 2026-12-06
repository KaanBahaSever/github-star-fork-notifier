#!/usr/bin/env python3
"""Zero-dependency GitHub Star & Fork email notifier (Gmail SMTP)."""

from __future__ import annotations

import datetime as dt
import html
import json
import math
import os
import pathlib
import smtplib
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage

STATE_FILE = pathlib.Path(os.environ.get("STATE_FILE", "state.json"))
GITHUB_USER = os.environ.get("GITHUB_USER", "KaanBahaSever").strip()
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
EXCLUDED_REPOS = {
    x.strip().lower()
    for x in os.environ.get("EXCLUDED_REPOS", "winget-pkgs").split(",")
    if x.strip()
}
IGNORE_SELF = os.environ.get("IGNORE_SELF", "false").lower() in ("1", "true", "yes")
DRY_RUN = os.environ.get("DRY_RUN", "false").lower() in ("1", "true", "yes")
SEND_TEST = os.environ.get("SEND_TEST", "false").lower() in ("1", "true", "yes")
TZ_OFFSET_HOURS = int(os.environ.get("TZ_OFFSET_HOURS", "3"))

GMAIL_USER = os.environ.get("GMAIL_USER", "").strip()
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
NOTIFY_EMAIL = os.environ.get("NOTIFY_EMAIL", "").strip() or GMAIL_USER

API_BASE = "https://api.github.com"
SEEN_CAP = 500
HEARTBEAT_DAYS = 30


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso_utc(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str | None) -> dt.datetime:
    if not s:
        return dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def fmt_local(s: str | None) -> str:
    if not s:
        return "-"
    tz = dt.timezone(dt.timedelta(hours=TZ_OFFSET_HOURS))
    local = parse_iso(s).astimezone(tz)
    sign = "+" if TZ_OFFSET_HOURS >= 0 else ""
    return local.strftime(f"%d.%m.%Y %H:%M (UTC{sign}{TZ_OFFSET_HOURS})")


def gh_get(path: str, accept: str = "application/vnd.github+json", allow_anon_fallback: bool = True):
    url = f"{API_BASE}{path}"
    base_headers = {
        "Accept": accept,
        "User-Agent": f"github-star-fork-notifier/{GITHUB_USER}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    attempts = []
    if GITHUB_TOKEN:
        auth_headers = dict(base_headers)
        auth_headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
        attempts.append(auth_headers)
    if not GITHUB_TOKEN or allow_anon_fallback:
        attempts.append(base_headers)

    last_err: Exception | None = None
    for idx, headers in enumerate(attempts):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")[:300]
            last_err = RuntimeError(f"GitHub API {e.code} on {path}: {body}")
            # Repo-scoped GITHUB_TOKEN returns 403 on other public repos; retry unauthenticated.
            if e.code == 403 and idx == 0 and len(attempts) > 1:
                continue
            raise last_err from e
    raise last_err or RuntimeError(f"GitHub API request failed on {path}")


def list_recent_public_events(user: str) -> tuple[dict[str, list[dict]], dict[str, list[dict]]]:
    """Return recent WatchEvent (star) and ForkEvent items for repos owned by user."""
    star_ev: dict[str, list[dict]] = {}
    fork_ev: dict[str, list[dict]] = {}
    try:
        items = gh_get(f"/users/{urllib.parse.quote(user)}/received_events/public?per_page=100")
    except Exception as e:
        print(f"Warning: received_events/public unavailable ({e}); falling back to counts only.")
        return star_ev, fork_ev

    prefix = f"{user.lower()}/"
    for ev in items:
        repo_full = (ev.get("repo") or {}).get("name") or ""
        if not repo_full.lower().startswith(prefix):
            continue
        repo_name = repo_full.split("/", 1)[1]
        if repo_name.lower() in EXCLUDED_REPOS:
            continue
        ev_type = ev.get("type")
        if ev_type == "WatchEvent":
            star_ev.setdefault(repo_name, []).append(ev)
        elif ev_type == "ForkEvent":
            fork_ev.setdefault(repo_name, []).append(ev)
    return star_ev, fork_ev


def list_public_repos(user: str) -> list[dict]:
    repos: list[dict] = []
    page = 1
    while True:
        q = urllib.parse.urlencode({"type": "owner", "per_page": 100, "page": page})
        batch = gh_get(f"/users/{urllib.parse.quote(user)}/repos?{q}")
        if not batch:
            break
        for r in batch:
            if r.get("fork"):
                continue
            if r.get("name", "").lower() in EXCLUDED_REPOS:
                continue
            repos.append(r)
        if len(batch) < 100:
            break
        page += 1
    repos.sort(key=lambda r: r["name"].lower())
    return repos


def fetch_recent_stargazers(owner: str, repo: str, total: int) -> list[dict]:
    if total <= 0:
        return []
    last_page = max(1, math.ceil(total / 100))
    owner_q = urllib.parse.quote(owner)
    repo_q = urllib.parse.quote(repo)
    items = gh_get(
        f"/repos/{owner_q}/{repo_q}/stargazers?per_page=100&page={last_page}",
        accept="application/vnd.github.star+json",
    )
    # Also fetch the previous page when the last page is thin so we don't miss bursts.
    if last_page > 1 and len(items) < 25:
        prev_items = gh_get(
            f"/repos/{owner_q}/{repo_q}/stargazers?per_page=100&page={last_page - 1}",
            accept="application/vnd.github.star+json",
        )
        items = prev_items + items
    return items


def fetch_recent_forks(owner: str, repo: str, total: int) -> list[dict]:
    if total <= 0:
        return []
    owner_q = urllib.parse.quote(owner)
    repo_q = urllib.parse.quote(repo)
    return gh_get(f"/repos/{owner_q}/{repo_q}/forks?sort=newest&per_page=30")


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {"initialized": False, "last_run_at": None, "heartbeat_at": None, "repos": {}}
    return json.loads(STATE_FILE.read_text(encoding="utf-8-sig"))


def save_state(state: dict) -> None:
    STATE_FILE.write_text(
        json.dumps(state, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def build_email(events: list[dict], summary: dict, is_test: bool = False) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = f"GitHub Radar <{GMAIL_USER}>"
    msg["To"] = NOTIFY_EMAIL

    if is_test and not events:
        msg["Subject"] = f"✅ GitHub Star & Fork Bildirimleri Aktif ({summary['repo_count']} repo)"
        plain = (
            f"Merhaba {GITHUB_USER},\n\n"
            f"GitHub Star & Fork bildirim sistemin başarıyla çalışıyor!\n"
            f"- İzlenen public repo: {summary['repo_count']}\n"
            f"- Toplam star: {summary['total_stars']}\n"
            f"- Toplam fork: {summary['total_forks']}\n\n"
            f"Bundan sonra mevcut veya yeni açacağın tüm public repolarına star/fork geldiğinde bu adrese e-posta gelecek.\n"
        )
        html_body = f"""<!doctype html>
<html><body style="margin:0;padding:24px;background:#f4f6f8;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;color:#1f2328;">
  <div style="max-width:560px;margin:0 auto;background:#ffffff;border:1px solid #e1e6eb;border-radius:14px;padding:24px;">
    <h2 style="margin:0 0 10px;font-size:20px;color:#111827;">✅ GitHub Star &amp; Fork Bildirimleri Aktif</h2>
    <p style="margin:0 0 16px;color:#4b5563;line-height:1.5;">
      Merhaba <strong>{html.escape(GITHUB_USER)}</strong>, test e-postan başarıyla ulaştı! Bundan sonra tüm public repolarına
      (ileride yeni açacakların dahil) <strong>Star</strong> veya <strong>Fork</strong> geldiğinde buraya anında bilgi düşecek.
    </p>
    <div style="display:flex;gap:12px;background:#f8fafc;border:1px solid #e5e7eb;border-radius:10px;padding:14px 16px;font-size:14px;">
      <div><strong>{summary['repo_count']}</strong> repo</div>
      <div>&middot;</div>
      <div>⭐ <strong>{summary['total_stars']}</strong> toplam star</div>
      <div>&middot;</div>
      <div>🍴 <strong>{summary['total_forks']}</strong> toplam fork</div>
    </div>
  </div>
</body></html>"""
        msg.set_content(plain)
        msg.add_alternative(html_body, subtype="html")
        return msg

    stars = [e for e in events if e["type"] == "star"]
    forks = [e for e in events if e["type"] == "fork"]

    if len(events) == 1:
        e = events[0]
        if e["type"] == "star":
            msg["Subject"] = f"⭐ Yeni Star: {e['repo']} ({e['total']}) — @{e['actor']}"
        else:
            msg["Subject"] = f"🍴 Yeni Fork: {e['repo']} ({e['total']}) — @{e['actor']}"
    else:
        parts = []
        if stars:
            parts.append(f"{len(stars)} Yeni Star")
        if forks:
            parts.append(f"{len(forks)} Yeni Fork")
        repo_names = sorted({e["repo"] for e in events})
        repos_str = ", ".join(repo_names[:3]) + ("…" if len(repo_names) > 3 else "")
        msg["Subject"] = f"🔔 GitHub: {', '.join(parts)} ({repos_str})"

    plain_lines = []
    cards_html = []
    for e in events:
        actor = e["actor"]
        actor_url = e["actor_url"]
        repo = e["repo"]
        repo_url = e["repo_url"]
        target_url = e.get("fork_url") or repo_url
        when = fmt_local(e["at"])
        total = e["total"]

        if e["type"] == "star":
            badge_bg, badge_fg, badge_txt = "#fef3c7", "#92400e", "⭐ YENİ STAR"
            action_plain = f"⭐ @{actor}, {repo} reposuna yıldız verdi (Toplam: {total}) — {when}\n   Profil: {actor_url}\n   Repo: {repo_url}"
            action_html = (
                f'<a href="{html.escape(actor_url)}" style="color:#111827;font-weight:700;text-decoration:none;">@{html.escape(actor)}</a> '
                f'<a href="{html.escape(repo_url)}" style="color:#0969da;font-weight:700;text-decoration:none;">{html.escape(repo)}</a> reposuna yıldız verdi.'
            )
            counter_html = f"Toplam star: <strong>{total}</strong>"
            btn_label = "Repoyu Aç →"
        else:
            badge_bg, badge_fg, badge_txt = "#dbeafe", "#1e40af", "🍴 YENİ FORK"
            fork_name = e.get("fork_full_name", repo)
            action_plain = f"🍴 @{actor}, {repo} reposunu fork'ladı → {fork_name} (Toplam: {total}) — {when}\n   Fork: {target_url}"
            action_html = (
                f'<a href="{html.escape(actor_url)}" style="color:#111827;font-weight:700;text-decoration:none;">@{html.escape(actor)}</a> '
                f'<a href="{html.escape(repo_url)}" style="color:#0969da;font-weight:700;text-decoration:none;">{html.escape(repo)}</a> reposunu fork&#39;ladı '
                f'(<a href="{html.escape(target_url)}" style="color:#0969da;text-decoration:none;">{html.escape(fork_name)}</a>).'
            )
            counter_html = f"Toplam fork: <strong>{total}</strong>"
            btn_label = "Fork&#39;u Aç →"

        plain_lines.append(action_plain)
        avatar = e.get("avatar_url") or ""
        avatar_sep = "&" if "?" in avatar else "?"
        avatar_tag = (
            f'<img src="{html.escape(avatar)}{avatar_sep}s=80" width="40" height="40" alt="" '
            f'style="border-radius:50%;display:block;border:1px solid #e5e7eb;">'
            if avatar
            else ""
        )
        cards_html.append(f"""
        <tr>
          <td style="padding:16px;border:1px solid #e5e7eb;border-radius:12px;background:#ffffff;">
            <table width="100%" cellpadding="0" cellspacing="0" border="0">
              <tr>
                <td width="48" valign="top" style="padding-right:12px;">{avatar_tag}</td>
                <td valign="top">
                  <span style="display:inline-block;padding:2px 8px;border-radius:999px;background:{badge_bg};color:{badge_fg};font-size:11px;font-weight:700;letter-spacing:.03em;margin-bottom:6px;">{badge_txt}</span>
                  <div style="font-size:15px;line-height:1.45;color:#1f2328;">{action_html}</div>
                  <div style="margin-top:8px;font-size:12.5px;color:#6b7280;">{counter_html} &middot; {html.escape(when)}</div>
                  <div style="margin-top:10px;">
                    <a href="{html.escape(target_url)}" style="display:inline-block;padding:6px 12px;background:#111827;color:#ffffff;font-size:12.5px;font-weight:600;border-radius:8px;text-decoration:none;">{btn_label}</a>
                  </div>
                </td>
              </tr>
            </table>
          </td>
        </tr>
        <tr><td style="height:10px;"></td></tr>""")

    html_body = f"""<!doctype html>
<html><body style="margin:0;padding:20px;background:#f4f6f8;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;color:#1f2328;">
  <table width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width:580px;margin:0 auto;">
    <tr>
      <td style="padding:0 4px 12px;font-size:13px;color:#6b7280;font-weight:600;">
        GitHub Star &amp; Fork Radar &middot; {html.escape(GITHUB_USER)}
      </td>
    </tr>
    {"".join(cards_html)}
    <tr>
      <td style="padding:8px 4px 0;font-size:12px;color:#9ca3af;">
        İzlenen public repo: {summary['repo_count']} &middot; Toplam ⭐ {summary['total_stars']} &middot; Toplam 🍴 {summary['total_forks']}
      </td>
    </tr>
  </table>
</body></html>"""

    msg.set_content("\n\n".join(plain_lines) + "\n")
    msg.add_alternative(html_body, subtype="html")
    return msg


def send_email(msg: EmailMessage) -> None:
    if not GMAIL_USER or not GMAIL_APP_PASSWORD or not NOTIFY_EMAIL:
        raise RuntimeError(
            "Missing GMAIL_USER / GMAIL_APP_PASSWORD / NOTIFY_EMAIL secrets. "
            "Add them in Repository Settings -> Secrets and variables -> Actions."
        )
    ctx = ssl.create_default_context()
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ctx, timeout=25) as server:
        server.login(GMAIL_USER, GMAIL_APP_PASSWORD)
        server.send_message(msg)


def main() -> int:
    now = utc_now()
    now_iso = iso_utc(now)
    state = load_state()
    was_initialized = bool(state.get("initialized"))
    prev_repos: dict = state.get("repos") or {}
    prev_run_dt = parse_iso(state.get("last_run_at"))

    repos = list_public_repos(GITHUB_USER)
    ev_stars_by_repo, ev_forks_by_repo = list_recent_public_events(GITHUB_USER)
    new_repos_state: dict = {}
    events: list[dict] = []

    total_stars = 0
    total_forks = 0

    for r in repos:
        name = r["name"]
        owner = r["owner"]["login"]
        repo_url = r["html_url"]
        stars_count = int(r.get("stargazers_count") or 0)
        forks_count = int(r.get("forks_count") or 0)
        total_stars += stars_count
        total_forks += forks_count

        prev = prev_repos.get(name)
        is_new_repo = was_initialized and prev is None

        seen_stars: list[str] = list((prev or {}).get("seen_stargazers") or [])
        seen_stars_set = set(seen_stars)
        prev_last_starred_dt = parse_iso((prev or {}).get("last_starred_at"))
        last_starred_at_str = (prev or {}).get("last_starred_at")
        last_starred_dt = prev_last_starred_dt

        seen_forks: list[str] = list((prev or {}).get("seen_forks") or [])
        seen_forks_set = set(seen_forks)
        prev_last_forked_dt = parse_iso((prev or {}).get("last_forked_at"))
        last_forked_at_str = (prev or {}).get("last_forked_at")
        last_forked_dt = prev_last_forked_dt

        repo_star_events = ev_stars_by_repo.get(name) or []
        repo_fork_events = ev_forks_by_repo.get(name) or []
        has_unseen_star_ev = any(
            ((ev.get("actor") or {}).get("login") not in seen_stars_set)
            and parse_iso(ev.get("created_at")) >= prev_last_starred_dt
            for ev in repo_star_events
        )
        has_unseen_fork_ev = any(
            ((((ev.get("payload") or {}).get("forkee") or {}).get("full_name") or "") not in seen_forks_set)
            and parse_iso(ev.get("created_at")) >= prev_last_forked_dt
            for ev in repo_fork_events
        )

        need_stars_fetch = stars_count > 0 and (
            (not was_initialized)
            or is_new_repo
            or stars_count > int((prev or {}).get("stars") or 0)
            or has_unseen_star_ev
        )
        need_forks_fetch = forks_count > 0 and (
            (not was_initialized)
            or is_new_repo
            or forks_count > int((prev or {}).get("forks") or 0)
            or has_unseen_fork_ev
        )

        # Fetch stargazers only when needed; fall back to received_events payload if rate-limited.
        if need_stars_fetch:
            stargazers: list[dict] = []
            try:
                stargazers = fetch_recent_stargazers(owner, name, stars_count)
            except Exception as e:
                print(f"Warning: stargazers fetch failed for {name} ({e}); using public events fallback.")
                for ev in reversed(repo_star_events):
                    actor = ev.get("actor") or {}
                    if actor.get("login"):
                        stargazers.append(
                            {
                                "starred_at": ev.get("created_at"),
                                "user": {
                                    "login": actor["login"],
                                    "html_url": f"https://github.com/{actor['login']}",
                                    "avatar_url": actor.get("avatar_url") or "",
                                },
                            }
                        )
            for item in stargazers:
                user = item.get("user") or {}
                login = user.get("login")
                starred_at = item.get("starred_at")
                if not login:
                    continue
                starred_dt = parse_iso(starred_at)
                if starred_at and starred_dt > last_starred_dt:
                    last_starred_at_str = starred_at
                    last_starred_dt = starred_dt

                if was_initialized and login not in seen_stars_set:
                    is_fresh = is_new_repo or starred_dt >= prev_last_starred_dt or starred_dt >= prev_run_dt
                    if is_fresh and not (IGNORE_SELF and login.lower() == GITHUB_USER.lower()):
                        events.append(
                            {
                                "type": "star",
                                "repo": name,
                                "repo_url": repo_url,
                                "actor": login,
                                "actor_url": user.get("html_url") or f"https://github.com/{login}",
                                "avatar_url": user.get("avatar_url") or "",
                                "at": starred_at or now_iso,
                                "total": stars_count,
                            }
                        )
                if login not in seen_stars_set:
                    seen_stars.append(login)
                    seen_stars_set.add(login)

        # Fetch forks only when needed; fall back to received_events payload if rate-limited.
        if need_forks_fetch:
            forks: list[dict] = []
            try:
                forks = fetch_recent_forks(owner, name, forks_count)
            except Exception as e:
                print(f"Warning: forks fetch failed for {name} ({e}); using public events fallback.")
                for ev in repo_fork_events:
                    actor = ev.get("actor") or {}
                    forkee = (ev.get("payload") or {}).get("forkee") or {}
                    if forkee.get("full_name") and actor.get("login"):
                        forks.append(
                            {
                                "full_name": forkee["full_name"],
                                "html_url": forkee.get("html_url") or f"https://github.com/{forkee['full_name']}",
                                "created_at": forkee.get("created_at") or ev.get("created_at"),
                                "owner": {
                                    "login": actor["login"],
                                    "html_url": f"https://github.com/{actor['login']}",
                                    "avatar_url": actor.get("avatar_url") or "",
                                },
                            }
                        )
            for fk in reversed(forks):
                full_name = fk.get("full_name")
                fk_owner = fk.get("owner") or {}
                login = fk_owner.get("login")
                created_at = fk.get("created_at")
                if not full_name or not login:
                    continue
                created_dt = parse_iso(created_at)
                if created_at and created_dt > last_forked_dt:
                    last_forked_at_str = created_at
                    last_forked_dt = created_dt

                if was_initialized and full_name not in seen_forks_set:
                    is_fresh = is_new_repo or created_dt >= prev_last_forked_dt or created_dt >= prev_run_dt
                    if is_fresh and not (IGNORE_SELF and login.lower() == GITHUB_USER.lower()):
                        events.append(
                            {
                                "type": "fork",
                                "repo": name,
                                "repo_url": repo_url,
                                "fork_full_name": full_name,
                                "fork_url": fk.get("html_url") or f"https://github.com/{full_name}",
                                "actor": login,
                                "actor_url": fk_owner.get("html_url") or f"https://github.com/{login}",
                                "avatar_url": fk_owner.get("avatar_url") or "",
                                "at": created_at or now_iso,
                                "total": forks_count,
                            }
                        )
                if full_name not in seen_forks_set:
                    seen_forks.append(full_name)
                    seen_forks_set.add(full_name)

        new_repos_state[name] = {
            "stars": stars_count,
            "forks": forks_count,
            "last_starred_at": last_starred_at_str,
            "last_forked_at": last_forked_at_str,
            "seen_stargazers": seen_stars[-SEEN_CAP:],
            "seen_forks": seen_forks[-SEEN_CAP:],
        }

    events.sort(key=lambda e: e.get("at") or "")
    summary = {
        "repo_count": len(repos),
        "total_stars": total_stars,
        "total_forks": total_forks,
    }

    print(
        f"Scanned {summary['repo_count']} public repos "
        f"(total stars={total_stars}, forks={total_forks}, new_events={len(events)})."
    )

    # Send email BEFORE saving state so a delivery failure retries cleanly next run.
    if events or SEND_TEST:
        msg = build_email(events, summary, is_test=SEND_TEST)
        print(f"Prepared email: {msg['Subject']}")
        if DRY_RUN:
            print("DRY_RUN=true -> skipping SMTP send.")
        else:
            send_email(msg)
            print(f"Email sent to {NOTIFY_EMAIL}.")
    elif not was_initialized:
        print("Initial snapshot complete; no backlog emails sent.")

    # Only persist state.json when something actually changed or a 30-day heartbeat is due.
    heartbeat_dt = parse_iso(state.get("heartbeat_at"))
    heartbeat_due = (now - heartbeat_dt).days >= HEARTBEAT_DAYS
    repos_changed = (not was_initialized) or (new_repos_state != prev_repos)

    if repos_changed or heartbeat_due:
        next_state = {
            "initialized": True,
            "last_run_at": now_iso,
            "heartbeat_at": now_iso if (heartbeat_due or not was_initialized) else state.get("heartbeat_at"),
            "repos": new_repos_state,
        }
        if DRY_RUN:
            print("DRY_RUN=true -> skipping state.json write.")
        else:
            save_state(next_state)
            print("Updated state.json.")
    else:
        print("No changes; state.json left untouched.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
