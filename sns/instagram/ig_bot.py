#!/usr/bin/env python3
"""PASSHARI Instagram 自動投稿・インサイト分析スクリプト（Python標準ライブラリのみ）

使い方:
  python sns/instagram/ig_bot.py status
  python sns/instagram/ig_bot.py verify
  python sns/instagram/ig_bot.py publish --id post-002 --dry-run
  python sns/instagram/ig_bot.py publish --id post-002
  python sns/instagram/ig_bot.py run-due --dry-run
  python sns/instagram/ig_bot.py insights --limit 10
  python sns/instagram/ig_bot.py refresh-token
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

API_VERSION = "v22.0"
IG_GRAPH_BASE = f"https://graph.instagram.com/{API_VERSION}"
FB_GRAPH_BASE = f"https://graph.facebook.com/{API_VERSION}"
GRAPH_ROOT = "https://graph.instagram.com"

REPO_ROOT = Path(__file__).resolve().parents[2]
ENV_PATH = REPO_ROOT / ".env"
QUEUE_PATH = Path(__file__).resolve().parent / "posts_queue.json"
REPORTS_DIR = Path(__file__).resolve().parent / "reports"
DEFAULT_ASSETS_REPO = REPO_ROOT / "tmp" / "passhari-sns-assets"
JST = dt.timezone(dt.timedelta(hours=9))


def load_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        values[key] = val
    return values


def get_config() -> dict[str, str]:
    file_env = load_dotenv(ENV_PATH)
    return {
        "IG_ACCESS_TOKEN": os.environ.get("IG_ACCESS_TOKEN") or file_env.get("IG_ACCESS_TOKEN", ""),
        "IG_USER_ID": os.environ.get("IG_USER_ID") or file_env.get("IG_USER_ID", ""),
        "IG_IMAGE_BASE_URL": (os.environ.get("IG_IMAGE_BASE_URL") or file_env.get("IG_IMAGE_BASE_URL", "")).rstrip("/"),
    }


def api_request(method: str, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    clean = {k: v for k, v in (params or {}).items() if v is not None}
    token = clean.pop("access_token", None)
    if method == "GET":
        full_url = f"{url}?{urllib.parse.urlencode(clean)}" if clean else url
        req = urllib.request.Request(full_url, method="GET")
    else:
        data = urllib.parse.urlencode(clean).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    if token:
        req.add_header("Authorization", f"Bearer {token}")

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Instagram API HTTP {e.code}: {detail}") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"Network error: {e.reason}") from None


def load_queue() -> dict[str, Any]:
    return json.loads(QUEUE_PATH.read_text(encoding="utf-8"))


def save_queue(data: dict[str, Any]) -> None:
    QUEUE_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def graph_base_for(token: str) -> str:
    return IG_GRAPH_BASE if token.startswith("IG") else FB_GRAPH_BASE


def resolve_user_id(cfg: dict[str, str]) -> tuple[str, str]:
    token = cfg["IG_ACCESS_TOKEN"]
    if not token:
        raise RuntimeError(".env の IG_ACCESS_TOKEN が未設定です。")
    base = graph_base_for(token)

    if cfg["IG_USER_ID"]:
        info = api_request("GET", f"{base}/{cfg['IG_USER_ID']}", {"fields": "id,username", "access_token": token})
        return str(info.get("id") or cfg["IG_USER_ID"]), str(info.get("username") or "")

    if token.startswith("IG"):
        me = api_request("GET", f"{base}/me", {"fields": "user_id,username", "access_token": token})
        user_id = str(me.get("user_id") or me.get("id") or "")
        username = str(me.get("username") or "")
        if user_id:
            return user_id, username
    else:
        # Unified Login (システムユーザートークン): まず assigned_instagram_accounts を確認
        for path in ("me/assigned_instagram_accounts", "me/instagram_accounts"):
            try:
                ig_accs = api_request(
                    "GET",
                    f"{base}/{path}",
                    {"fields": "id,username", "access_token": token},
                )
                for ig in ig_accs.get("data", []):
                    if ig.get("id"):
                        return str(ig["id"]), str(ig.get("username") or "")
            except RuntimeError:
                pass

        # 従来のFacebookページ経由フォールバック
        try:
            pages = api_request(
                "GET",
                f"{base}/me/accounts",
                {"fields": "instagram_business_account{id,username}", "access_token": token},
            )
            for page in pages.get("data", []):
                ig = page.get("instagram_business_account")
                if ig and ig.get("id"):
                    return str(ig["id"]), str(ig.get("username") or "")
        except RuntimeError:
            pass

        raise RuntimeError(
            "Facebook Graph API には接続できましたが、Instagram Business Account ID を自動取得できませんでした。"
            ".env の IG_USER_ID に設定してください。"
        )

    raise RuntimeError("Instagram User ID を取得できませんでした。")


def build_image_url(rel_path: str, base_url: str) -> str:
    if rel_path.startswith("http://") or rel_path.startswith("https://"):
        return rel_path
    if not base_url:
        raise RuntimeError(".env の IG_IMAGE_BASE_URL が未設定です（公開HTTPS URLのベースを指定してください）。")
    return f"{base_url}/{rel_path.lstrip('/')}"


def wait_container_ready(container_id: str, token: str, timeout_sec: int = 60) -> None:
    base = graph_base_for(token)
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        res = api_request(
            "GET",
            f"{base}/{container_id}",
            {"fields": "status_code,status", "access_token": token},
        )
        status = res.get("status_code") or res.get("status")
        if status in ("FINISHED", "PUBLISHED", None):
            return
        if status in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"メディアコンテナ作成に失敗しました: {res}")
        time.sleep(2)
    raise RuntimeError(f"メディアコンテナ処理がタイムアウトしました: {container_id}")


def sync_images_to_repo(images: list[str], dry_run: bool) -> None:
    repo_dir = DEFAULT_ASSETS_REPO
    if not (repo_dir / ".git").exists():
        return
    copied: list[str] = []
    for rel in images:
        if rel.startswith("http://") or rel.startswith("https://"):
            continue
        src = REPO_ROOT / rel
        dst = repo_dir / rel
        if not src.exists():
            raise RuntimeError(f"ローカル画像が見つかりません: {src}")
        if not dst.exists() or src.read_bytes() != dst.read_bytes():
            if not dry_run:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
            copied.append(rel)

    if not copied:
        return
    if dry_run:
        print(f"[DRY-RUN] sync {len(copied)} image(s) to {repo_dir}")
        return

    subprocess.run(["git", "-C", str(repo_dir), "add", "--"] + copied, check=True)
    status = subprocess.run(
        ["git", "-C", str(repo_dir), "status", "--porcelain"],
        check=True,
        capture_output=True,
        text=True,
    )
    if status.stdout.strip():
        subprocess.run(
            ["git", "-C", str(repo_dir), "commit", "-m", f"Sync {len(copied)} SNS asset(s)"],
            check=True,
        )
        subprocess.run(["git", "-C", str(repo_dir), "push"], check=True)
        # GitHub raw CDN 反映待ちのため少し待機
        time.sleep(3)


def publish_post(post: dict[str, Any], cfg: dict[str, str], dry_run: bool) -> str:
    media_type = str(post.get("media_type") or "IMAGE").upper()
    caption: str = post["caption"]
    base_url = cfg["IG_IMAGE_BASE_URL"] or "https://example.com/passhari"

    if media_type == "REELS":
        video_rel: str = post.get("video") or ""
        if not video_rel:
            raise RuntimeError(f"Reels投稿 {post['id']} に video が指定されていません。")
        if not video_rel.startswith("http") and not (REPO_ROOT / video_rel).exists():
            raise RuntimeError(f"ローカル動画が見つかりません: {REPO_ROOT / video_rel}")

        sync_images_to_repo([video_rel], dry_run=dry_run)
        video_url = build_image_url(video_rel, base_url)
        if dry_run:
            print(f"[DRY-RUN] id={post['id']} mode=REELS scheduled={post['scheduled_at']}")
            print(f"  video: {video_url}")
            print(f"  caption ({len(caption)} chars): {caption.splitlines()[0]}...")
            return "dry-run-media-id"

        if not cfg["IG_IMAGE_BASE_URL"]:
            raise RuntimeError(".env の IG_IMAGE_BASE_URL が未設定です。")

        token = cfg["IG_ACCESS_TOKEN"]
        base = graph_base_for(token)
        user_id, username = resolve_user_id(cfg)
        print(f"アカウント @{username} (id={user_id}) へ {post['id']} (REELS) を投稿します...")
        container = api_request(
            "POST",
            f"{base}/{user_id}/media",
            {
                "media_type": "REELS",
                "video_url": video_url,
                "caption": caption,
                "share_to_feed": "true",
                "access_token": token,
            },
        )
        creation_id = container["id"]
        wait_container_ready(creation_id, token, timeout_sec=180)
        published = api_request(
            "POST",
            f"{base}/{user_id}/media_publish",
            {"creation_id": creation_id, "access_token": token},
        )
        media_id = str(published["id"])
        print(f"Reels投稿完了: {post['id']} -> media_id={media_id}")
        return media_id

    images: list[str] = post.get("images") or []
    if not images:
        raise RuntimeError(f"投稿 {post['id']} に画像が指定されていません。")

    for rel in images:
        local_file = REPO_ROOT / rel
        if not rel.startswith("http") and not local_file.exists():
            raise RuntimeError(f"ローカル画像が見つかりません: {local_file}")

    sync_images_to_repo(images, dry_run=dry_run)

    image_urls = [build_image_url(p, base_url) for p in images]

    if dry_run:
        mode = "CAROUSEL" if len(image_urls) > 1 else "SINGLE"
        print(f"[DRY-RUN] id={post['id']} mode={mode} scheduled={post['scheduled_at']}")
        for idx, url in enumerate(image_urls, 1):
            print(f"  image[{idx}]: {url}")
        print(f"  caption ({len(caption)} chars): {caption.splitlines()[0]}...")
        return "dry-run-media-id"

    if not cfg["IG_IMAGE_BASE_URL"]:
        raise RuntimeError(".env の IG_IMAGE_BASE_URL が未設定です。")

    token = cfg["IG_ACCESS_TOKEN"]
    base = graph_base_for(token)
    user_id, username = resolve_user_id(cfg)
    print(f"アカウント @{username} (id={user_id}) へ {post['id']} を投稿します...")

    if len(image_urls) == 1:
        container = api_request(
            "POST",
            f"{base}/{user_id}/media",
            {"image_url": image_urls[0], "caption": caption, "access_token": token},
        )
        creation_id = container["id"]
        wait_container_ready(creation_id, token)
    else:
        child_ids: list[str] = []
        for url in image_urls:
            child = api_request(
                "POST",
                f"{base}/{user_id}/media",
                {"image_url": url, "is_carousel_item": "true", "access_token": token},
            )
            child_id = child["id"]
            wait_container_ready(child_id, token)
            child_ids.append(child_id)

        carousel = api_request(
            "POST",
            f"{base}/{user_id}/media",
            {
                "media_type": "CAROUSEL",
                "children": ",".join(child_ids),
                "caption": caption,
                "access_token": token,
            },
        )
        creation_id = carousel["id"]
        wait_container_ready(creation_id, token)

    published = api_request(
        "POST",
        f"{base}/{user_id}/media_publish",
        {"creation_id": creation_id, "access_token": token},
    )
    media_id = str(published["id"])
    print(f"投稿完了: {post['id']} -> media_id={media_id}")
    return media_id


def cmd_status(_args: argparse.Namespace) -> int:
    queue = load_queue()
    cfg = get_config()
    now = dt.datetime.now(JST)
    print(f"Account: {queue.get('account')} | Now (JST): {now.isoformat(timespec='minutes')}")
    print(
        f"Config: token={'SET' if cfg['IG_ACCESS_TOKEN'] else 'MISSING'}, "
        f"user_id={'SET' if cfg['IG_USER_ID'] else 'AUTO'}, "
        f"image_base_url={'SET' if cfg['IG_IMAGE_BASE_URL'] else 'MISSING'}"
    )
    print("-" * 72)
    for post in queue["posts"]:
        if str(post.get("media_type") or "").upper() == "REELS":
            v = post.get("video") or ""
            ok = v.startswith("http") or (REPO_ROOT / v).exists()
            img_state = "REELS OK" if ok else f"欠損:{v}"
        else:
            missing = [p for p in post.get("images", []) if not p.startswith("http") and not (REPO_ROOT / p).exists()]
            img_state = f"{len(post.get('images', []))}枚OK" if not missing else f"欠損:{missing}"
        print(f"{post['id']:8s} | {post['status']:9s} | {post['scheduled_at']} | {img_state:8s} | {post['title']}")
    return 0


def cmd_verify(_args: argparse.Namespace) -> int:
    cfg = get_config()
    user_id, username = resolve_user_id(cfg)
    print(f"OK: @{username} (user_id={user_id}) に接続できました。")
    return 0


def cmd_publish(args: argparse.Namespace) -> int:
    queue = load_queue()
    cfg = get_config()
    target = next((p for p in queue["posts"] if p["id"] == args.id), None)
    if not target:
        raise RuntimeError(f"投稿IDが見つかりません: {args.id}")
    if target["status"] == "published" and not args.force:
        print(f"{args.id} はすでに公開済みです（再実行するには --force を指定してください）。")
        return 0

    media_id = publish_post(target, cfg, dry_run=args.dry_run)
    if not args.dry_run:
        target["status"] = "published"
        target["published_media_id"] = media_id
        target["published_at"] = dt.datetime.now(JST).isoformat(timespec="seconds")
        save_queue(queue)
    return 0


def cmd_run_due(args: argparse.Namespace) -> int:
    queue = load_queue()
    cfg = get_config()
    now = dt.datetime.now(JST)
    due_posts = []
    for post in queue["posts"]:
        if post["status"] != "pending":
            continue
        sched = dt.datetime.fromisoformat(post["scheduled_at"])
        if sched <= now:
            due_posts.append(post)

    if not due_posts:
        print(f"現在時刻 ({now.isoformat(timespec='minutes')}) 時点で公開予定の pending 投稿はありません。")
        return 0

    for post in due_posts:
        media_id = publish_post(post, cfg, dry_run=args.dry_run)
        if not args.dry_run:
            post["status"] = "published"
            post["published_media_id"] = media_id
            post["published_at"] = dt.datetime.now(JST).isoformat(timespec="seconds")
            save_queue(queue)
    return 0


def cmd_insights(args: argparse.Namespace) -> int:
    cfg = get_config()
    token = cfg["IG_ACCESS_TOKEN"]
    base = graph_base_for(token)
    user_id, username = resolve_user_id(cfg)
    media_res = api_request(
        "GET",
        f"{base}/{user_id}/media",
        {
            "fields": "id,caption,media_type,timestamp,permalink,like_count,comments_count",
            "limit": args.limit,
            "access_token": token,
        },
    )
    items = media_res.get("data", [])
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    today = dt.datetime.now(JST).strftime("%Y-%m-%d")
    report_path = REPORTS_DIR / f"insights-{today}.md"

    lines = [
        f"# Instagram インサイトレポート ({today})",
        "",
        f"- アカウント: `@{username}`",
        f"- 対象件数: {len(items)} 件",
        "",
        "| 投稿日 | 形式 | いいね | コメント | リーチ | 保存 | シェア | 冒頭 |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
    ]
    for item in items:
        mid = item["id"]
        metrics: dict[str, Any] = {}
        try:
            ins = api_request(
                "GET",
                f"{base}/{mid}/insights",
                {"metric": "reach,saved,shares", "access_token": token},
            )
            for row in ins.get("data", []):
                vals = row.get("values") or [{}]
                metrics[row["name"]] = vals[0].get("value", "-")
        except RuntimeError:
            pass

        ts = (item.get("timestamp") or "")[:10]
        mtype = item.get("media_type", "-")
        likes = item.get("like_count", "-")
        comments = item.get("comments_count", "-")
        head = ((item.get("caption") or "").splitlines() or [""])[0][:28].replace("|", "｜")
        lines.append(
            f"| {ts} | {mtype} | {likes} | {comments} | "
            f"{metrics.get('reach', '-')} | {metrics.get('saved', '-')} | {metrics.get('shares', '-')} | {head} |"
        )

    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"レポートを出力しました: {report_path}")
    return 0


def cmd_refresh_token(_args: argparse.Namespace) -> int:
    cfg = get_config()
    token = cfg["IG_ACCESS_TOKEN"]
    if not token:
        raise RuntimeError(".env の IG_ACCESS_TOKEN が未設定です。")
    res = api_request(
        "GET",
        f"{GRAPH_ROOT}/refresh_access_token",
        {"grant_type": "ig_refresh_token", "access_token": token},
    )
    new_token = res.get("access_token")
    expires_in = res.get("expires_in", 0)
    if not new_token:
        raise RuntimeError("トークンの更新レスポンスに access_token が含まれていません。")

    lines = ENV_PATH.read_text(encoding="utf-8").splitlines()
    updated = False
    for i, line in enumerate(lines):
        if line.startswith("IG_ACCESS_TOKEN="):
            lines[i] = f"IG_ACCESS_TOKEN={new_token}"
            updated = True
            break
    if not updated:
        lines.append(f"IG_ACCESS_TOKEN={new_token}")
    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    days = round(int(expires_in) / 86400, 1) if expires_in else "?"
    print(f"アクセストークンを更新し .env に保存しました（有効期限: 約 {days} 日）。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="PASSHARI Instagram 自動運用ツール")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="投稿キューと設定状況を表示")
    sub.add_parser("verify", help="アクセストークンと接続先アカウントを確認")

    p_pub = sub.add_parser("publish", help="指定IDの投稿を公開")
    p_pub.add_argument("--id", required=True, help="posts_queue.json の投稿ID (例: post-002)")
    p_pub.add_argument("--dry-run", action="store_true", help="API送信せず内容だけ確認")
    p_pub.add_argument("--force", action="store_true", help="公開済みでも強制実行")

    p_due = sub.add_parser("run-due", help="予定時刻を過ぎた pending 投稿を自動公開")
    p_due.add_argument("--dry-run", action="store_true", help="API送信せず対象だけ確認")

    p_ins = sub.add_parser("insights", help="直近投稿のインサイトをMarkdown出力")
    p_ins.add_argument("--limit", type=int, default=10, help="取得件数 (デフォルト: 10)")

    sub.add_parser("refresh-token", help="長期アクセストークン（60日）を自動更新して .env に保存")
    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    handlers = {
        "status": cmd_status,
        "verify": cmd_verify,
        "publish": cmd_publish,
        "run-due": cmd_run_due,
        "insights": cmd_insights,
        "refresh-token": cmd_refresh_token,
    }
    try:
        return handlers[args.command](args)
    except RuntimeError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
