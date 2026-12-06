"""按文章链接手动导入公众号文章。

导入的文章与自动采集共用同一套 ID 规则：微信读书 reviewId 形如
``MP_WXS_<bookId>_<articleToken>``，末尾段即原文短链 token（``_`` 写成 ``~``）。
用链接 token 构造相同 reviewId 后，列表补抓会把导入文章识别为已入库并跳过，
不会重复入库或覆盖。导入来源标记写在 extinfo.source=manual_import，
补抓停止边界只认自动采集文章（见 weread_mp._collect_via_article_list）。
"""
from __future__ import annotations

import json
import re
import time

from core.article_content import is_usable_article_content
from core.db import DB
from core.models.article import Article
from core.models.base import DATA_STATUS
from core.models.feed import Feed
from core.print import print_info, print_warning

_TOKEN_RE = re.compile(r"mp\.weixin\.qq\.com/s/([A-Za-z0-9_-]+)")


def parse_mp_token(url: str) -> str:
    match = _TOKEN_RE.search(url or "")
    return match.group(1) if match else ""


def build_review_id(mp_id: str, token: str) -> str:
    return f"{mp_id}_{str(token).replace('_', '~')}"


def stored_article_id(mp_id: str, review_id: str) -> str:
    return f"{mp_id}-{review_id}".replace("MP_WXS_", "")


def _find_existing(session, mp_id: str, review_id: str, urls: list):
    stored_id = stored_article_id(mp_id, review_id)
    row = (
        session.query(Article)
        .filter(Article.mp_id == mp_id, Article.id == stored_id)
        .first()
    )
    if row is not None:
        return row
    for url in urls:
        if not url:
            continue
        row = (
            session.query(Article)
            .filter(Article.mp_id == mp_id, Article.url == url)
            .first()
        )
        if row is not None:
            return row
    return None


def import_article_by_url(url: str, mp_id: str = "") -> dict:
    """导入单篇公众号文章，返回 {url, status, title?, reason?, warning?}。

    status: imported / duplicate / failed
    """
    url = (url or "").strip()
    result = {"url": url, "status": "failed", "title": "", "reason": "", "warning": ""}
    if not url or "mp.weixin.qq.com" not in url:
        result["reason"] = "链接不是公众号文章链接（mp.weixin.qq.com）"
        return result

    token = parse_mp_token(url)

    # 先抓取：需要正文与公众号 biz 信息；抓取失败不落库
    from driver.wxarticle import Web

    try:
        fetched = Web.get_article_content(url) or {}
    except Exception as exc:  # pragma: no cover - 网络层异常
        result["reason"] = f"抓取失败：{exc}"
        return result

    fetch_error = (fetched.get("fetch_error") or "").strip()
    content = (fetched.get("content") or "").strip()
    if fetch_error:
        result["reason"] = f"抓取失败：{fetch_error}"
        return result
    if not is_usable_article_content(content):
        result["reason"] = "正文为空或命中验证/错误页，未导入"
        return result

    if not token:
        token = str(fetched.get("id") or "").strip()
    if not token:
        result["reason"] = "无法从链接解析文章 token（仅支持 mp.weixin.qq.com/s/ 短链）"
        return result

    canonical_url = f"https://mp.weixin.qq.com/s/{token}"
    mp_info = fetched.get("mp_info") or {}
    biz = str(mp_info.get("biz") or "").strip()
    title = (fetched.get("title") or "").strip()
    result["title"] = title

    session = DB.get_session()
    try:
        feed = None
        if mp_id:
            feed = session.query(Feed).filter(Feed.id == mp_id).first()
            if feed is None:
                result["reason"] = "所选公众号不存在"
                return result
            if biz and feed.faker_id and biz != feed.faker_id:
                result["warning"] = "文章所属公众号与所选公众号不一致，已按所选公众号导入"
        elif biz:
            feed = session.query(Feed).filter(Feed.faker_id == biz).first()
            if feed is None:
                result["reason"] = "未找到文章对应的公众号订阅，请先添加订阅或手动选择公众号"
                return result
            mp_id = feed.id
        else:
            result["reason"] = "未选择公众号且无法自动匹配"
            return result

        review_id = build_review_id(mp_id, token)
        existing = _find_existing(session, mp_id, review_id, [canonical_url, url])
        if existing is not None:
            result["status"] = "duplicate"
            result["title"] = existing.title or title
            result["reason"] = "文章已在库中，未重复导入"
            return result
    finally:
        session.close()

    now = int(time.time())
    publish_time = int(fetched.get("publish_time") or 0) or now
    article_data = {
        "id": review_id,
        "mp_id": mp_id,
        "title": title,
        "pic_url": (fetched.get("topic_image") or "").strip(),
        "url": canonical_url,
        "description": (fetched.get("description") or "").strip(),
        "content": content,
        "status": DATA_STATUS.ACTIVE,
        "publish_time": publish_time,
        "create_time": now,
        "show_type": int(fetched.get("article_type") or 0),
        "extinfo": json.dumps(
            {
                "source": "manual_import",
                "imported_at": now,
                "source_url": url,
            },
            ensure_ascii=False,
        ),
    }
    if DB.add_article(article_data, check_exist=True):
        result["status"] = "imported"
        print_info(f"手动导入文章成功: {title} ({canonical_url})")
    else:
        # add_article 返回 False 表示命中已有记录（并发或链接变体）
        result["status"] = "duplicate"
        result["reason"] = "文章已在库中，未重复导入"
        print_warning(f"手动导入命中已有文章: {canonical_url}")
    return result
