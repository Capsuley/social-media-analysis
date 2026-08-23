# -*- coding: utf-8 -*-
"""Offline unit tests for weibo_feishu_digest.py.

Run with:
    python -m unittest test_weibo_feishu_digest -v
or:
    python weibo_feishu_digest.py --self-test

No network access is required.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta

import weibo_feishu_digest as wd
import weibo_cookie_refresh as wcr


NOW = datetime(2026, 8, 4, 12, 0, 0, tzinfo=wd.CST)


class TestParseCreatedAt(unittest.TestCase):
    def test_just_now(self):
        self.assertEqual(wd.parse_created_at("刚刚", now=NOW), NOW)

    def test_relative_minutes(self):
        self.assertEqual(wd.parse_created_at("35分钟前", now=NOW), NOW - timedelta(minutes=35))

    def test_relative_minutes_short_form(self):
        self.assertEqual(wd.parse_created_at("7分前", now=NOW), NOW - timedelta(minutes=7))

    def test_relative_hours(self):
        self.assertEqual(wd.parse_created_at("3小时前", now=NOW), NOW - timedelta(hours=3))

    def test_relative_seconds(self):
        self.assertEqual(wd.parse_created_at("40秒前", now=NOW), NOW - timedelta(seconds=40))

    def test_today(self):
        parsed = wd.parse_created_at("今天 09:05", now=NOW)
        self.assertEqual(parsed, datetime(2026, 8, 4, 9, 5, tzinfo=wd.CST))

    def test_yesterday(self):
        parsed = wd.parse_created_at("昨天 21:30", now=NOW)
        self.assertEqual(parsed, datetime(2026, 8, 3, 21, 30, tzinfo=wd.CST))

    def test_short_date_current_year(self):
        parsed = wd.parse_created_at("07-29", now=NOW)
        self.assertEqual(parsed, datetime(2026, 7, 29, 0, 0, tzinfo=wd.CST))

    def test_short_date_rolls_back_a_year_when_in_future(self):
        parsed = wd.parse_created_at("12-25", now=NOW)
        self.assertEqual(parsed, datetime(2025, 12, 25, 0, 0, tzinfo=wd.CST))

    def test_full_date(self):
        parsed = wd.parse_created_at("2024-12-31", now=NOW)
        self.assertEqual(parsed, datetime(2024, 12, 31, 0, 0, tzinfo=wd.CST))

    def test_absolute_weibo_format(self):
        parsed = wd.parse_created_at("Tue Aug 04 15:24:02 +0800 2026", now=NOW)
        self.assertEqual(parsed, datetime(2026, 8, 4, 15, 24, 2, tzinfo=wd.CST))

    def test_absolute_format_other_timezone_is_converted(self):
        parsed = wd.parse_created_at("Tue Aug 04 07:24:02 +0000 2026", now=NOW)
        self.assertEqual(parsed, datetime(2026, 8, 4, 15, 24, 2, tzinfo=wd.CST))

    def test_unparseable(self):
        self.assertIsNone(wd.parse_created_at("not a date", now=NOW))
        self.assertIsNone(wd.parse_created_at("", now=NOW))
        self.assertIsNone(wd.parse_created_at(None, now=NOW))


class TestHtmlToText(unittest.TestCase):
    def test_br_and_entities(self):
        raw = "今天大盘<br />继续反弹&amp;放量"
        self.assertEqual(wd.html_to_text(raw), "今天大盘\n继续反弹&放量")

    def test_anchor_text_is_kept(self):
        raw = '关注 <a href="https://weibo.com/x">#A股#</a> 走势'
        self.assertEqual(wd.html_to_text(raw), "关注 #A股# 走势")

    def test_emoji_image_alt_is_kept(self):
        raw = '很强<img alt="[good]" src="x.png" />'
        self.assertEqual(wd.html_to_text(raw), "很强[good]")

    def test_image_without_alt_is_dropped(self):
        raw = '看图<img src="x.png" />'
        self.assertEqual(wd.html_to_text(raw), "看图")

    def test_trailing_fulltext_marker_removed(self):
        raw = '这是一段很长的正文 <a href="/status/x">全文</a>'
        self.assertEqual(wd.html_to_text(raw), "这是一段很长的正文")

    def test_empty(self):
        self.assertEqual(wd.html_to_text(None), "")
        self.assertEqual(wd.html_to_text(""), "")


class TestTruncate(unittest.TestCase):
    def test_no_truncation_needed(self):
        self.assertEqual(wd.truncate("abc", 10), "abc")

    def test_truncates_with_suffix(self):
        out = wd.truncate("abcdefghij", 5)
        self.assertEqual(len(out), 5)
        self.assertTrue(out.endswith("…"))


class TestStockDetection(unittest.TestCase):
    def test_codes_are_extracted(self):
        text = "关注600519、000001、300750、688981"
        codes = wd.extract_entities(text)["codes"]
        self.assertEqual(set(codes), {"600519", "000001", "300750", "688981"})

    def test_prefixed_code(self):
        self.assertIn("600519", wd.extract_entities("sh600519 走强")["codes"])

    def test_plain_index_points_are_not_codes(self):
        self.assertEqual(wd.extract_entities("上证3000点附近")["codes"], [])

    def test_long_digit_runs_are_not_codes(self):
        self.assertEqual(wd.extract_entities("订单号 6005190001")["codes"], [])

    def test_cashtags_and_topics(self):
        entities = wd.extract_entities("$贵州茅台$ 与 #A股行情# 都不错")
        self.assertEqual(entities["cashtags"], ["贵州茅台"])
        self.assertEqual(entities["topics"], ["A股行情"])

    def test_sectors(self):
        sectors = wd.extract_entities("半导体和新能源板块领涨")["sectors"]
        self.assertIn("半导体", sectors)
        self.assertIn("新能源", sectors)
        self.assertIn("板块", sectors)

    def test_relevance_scoring(self):
        stocky = "大盘放量反弹，创业板涨停股增多，建议控制仓位"
        chatty = "今天天气不错，出去走走"
        self.assertGreater(wd.relevance_score(stocky), wd.relevance_score(chatty))
        self.assertTrue(wd.is_stock_related(stocky))
        self.assertFalse(wd.is_stock_related(chatty))

    def test_sentiment(self):
        label, bull, bear = wd.sentiment_of("坚决看多，逢低买入加仓")
        self.assertEqual(label, "偏多")
        self.assertGreater(bull, bear)

        label, bull, bear = wd.sentiment_of("风险很大，建议减仓止损")
        self.assertEqual(label, "偏空")
        self.assertGreater(bear, bull)

        label, _, _ = wd.sentiment_of("今天没什么可说的")
        self.assertEqual(label, "中性")


class TestKeySentences(unittest.TestCase):
    def test_picks_the_most_stock_dense_sentence(self):
        text = "天气不错。大盘放量涨停突破。"
        self.assertEqual(wd.key_sentences(text, max_sentences=1), "大盘放量涨停突破")

    def test_preserves_original_order(self):
        text = "创业板反弹。天气不错。主力资金流入。"
        out = wd.key_sentences(text, max_sentences=2)
        self.assertEqual(out, "创业板反弹。主力资金流入")

    def test_handles_text_without_punctuation(self):
        self.assertEqual(wd.key_sentences("大盘反弹", max_sentences=2), "大盘反弹")


class TestIterMblogs(unittest.TestCase):
    def test_flat_and_nested_cards(self):
        cards = [
            {"card_type": 9, "mblog": {"id": "1"}},
            {"card_type": 11, "card_group": [{"card_type": 9, "mblog": {"id": "2"}}]},
            {"card_type": 4},
            "junk",
        ]
        ids = [m["id"] for m in wd.iter_mblogs(cards)]
        self.assertEqual(ids, ["1", "2"])

    def test_non_list_input(self):
        self.assertEqual(list(wd.iter_mblogs(None)), [])


class TestToPost(unittest.TestCase):
    def setUp(self):
        self.client = wd.WeiboClient(wd.Config(uid="1216826604"))

    def test_basic_post(self):
        mblog = {
            "id": "5001",
            "bid": "Abc123",
            "created_at": "2小时前",
            "text": "今天<br />大盘放量反弹",
            "user": {"id": 1216826604, "screen_name": "wu2198"},
            "reposts_count": 12,
            "comments_count": 3,
            "attitudes_count": 45,
            "source": "iPhone客户端",
        }
        post = self.client.to_post(mblog, now=NOW)
        self.assertIsNotNone(post)
        self.assertEqual(post.id, "5001")
        self.assertEqual(post.created_at, NOW - timedelta(hours=2))
        self.assertEqual(post.text, "今天\n大盘放量反弹")
        self.assertEqual(post.url, "https://weibo.com/1216826604/Abc123")
        self.assertEqual((post.reposts, post.comments, post.likes), (12, 3, 45))
        self.assertFalse(post.is_retweet)
        self.assertFalse(post.pinned)

    def test_pinned_flag(self):
        mblog = {"id": "1", "created_at": "刚刚", "text": "x", "title": {"text": "置顶"}}
        post = self.client.to_post(mblog, now=NOW)
        self.assertTrue(post.pinned)

    def test_retweet(self):
        mblog = {
            "id": "7",
            "created_at": "刚刚",
            "text": "说得好",
            "retweeted_status": {
                "id": "6",
                "text": "创业板涨停潮",
                "user": {"screen_name": "someone"},
                "isLongText": True,
            },
        }
        post = self.client.to_post(mblog, now=NOW)
        self.assertTrue(post.is_retweet)
        self.assertEqual(post.retweet_author, "someone")
        self.assertEqual(post.retweet_id, "6")
        self.assertTrue(post.retweet_is_long)
        self.assertIn("说得好", post.display_text)
        self.assertIn("创业板涨停潮", post.display_text)
        self.assertIn("@someone", post.display_text)

    def test_url_fallback_without_bid(self):
        post = self.client.to_post({"id": "9", "created_at": "刚刚", "text": "x"}, now=NOW)
        self.assertEqual(post.url, "https://m.weibo.cn/detail/9")

    def test_rejects_missing_id_or_time(self):
        self.assertIsNone(self.client.to_post({"created_at": "刚刚", "text": "x"}, now=NOW))
        self.assertIsNone(self.client.to_post({"id": "1", "created_at": "???"}, now=NOW))


class TestHeuristicSummary(unittest.TestCase):
    def _post(self, text, hour=10, pid="1"):
        return wd.Post(
            id=pid,
            bid="B" + pid,
            created_at=datetime(2026, 8, 4, hour, 0, tzinfo=wd.CST),
            text=text,
            url="https://weibo.com/1216826604/B" + pid,
        )

    def test_sections_and_entities(self):
        posts = [
            self._post("大盘放量反弹，600519 走强，建议逢低加仓", hour=9, pid="1"),
            self._post("创业板板块调整，注意风险，适当减仓", hour=11, pid="2"),
        ]
        body = wd.summarize_heuristic(posts)
        self.assertIn("市场总体观点", body)
        self.assertIn("提及的个股与板块", body)
        self.assertIn("原文要点速览", body)
        self.assertIn("600519", body)
        self.assertIn("09:00", body)
        self.assertIn("11:00", body)

    def test_empty_posts(self):
        self.assertIn("没有抓取到", wd.summarize_heuristic([]))

    def test_summarize_falls_back_to_heuristic_without_api_key(self):
        cfg = wd.Config(summarizer="auto", llm_api_key="")
        summary = wd.summarize([self._post("大盘反弹涨停")], cfg)
        self.assertEqual(summary.engine, "heuristic")
        self.assertEqual(summary.post_count, 1)


class TestFeishuHelpers(unittest.TestCase):
    def test_sign_matches_feishu_algorithm(self):
        secret = "s3cret"
        timestamp = "1700000000"
        expected = base64.b64encode(
            hmac.new(
                "{}\n{}".format(timestamp, secret).encode("utf-8"), digestmod=hashlib.sha256
            ).digest()
        ).decode("utf-8")
        self.assertEqual(wd.feishu_sign(secret, timestamp), expected)

    def test_sign_is_32_bytes(self):
        self.assertEqual(len(base64.b64decode(wd.feishu_sign("x", "1"))), 32)

    def test_chunk_markdown_respects_size_and_keeps_lines(self):
        body = "\n".join("line-{}".format(i) for i in range(200))
        chunks = wd.chunk_markdown(body, chunk_size=100)
        self.assertTrue(all(len(c) <= 100 for c in chunks))
        rejoined = "\n".join(chunks)
        for i in range(200):
            self.assertIn("line-{}".format(i), rejoined)

    def test_chunk_markdown_splits_a_single_huge_line(self):
        chunks = wd.chunk_markdown("x" * 250, chunk_size=100)
        self.assertTrue(all(len(c) <= 100 for c in chunks))
        self.assertEqual("".join(chunks), "x" * 250)

    def test_chunk_markdown_empty(self):
        self.assertEqual(wd.chunk_markdown(""), [""])

    def test_split_message_short_body(self):
        self.assertEqual(wd.split_message("hello", limit=100), ["hello"])

    def test_split_message_long_body(self):
        body = "\n".join("line-{}".format(i) for i in range(500))
        parts = wd.split_message(body, limit=400)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(p) <= 400 for p in parts))

    def test_build_card_structure(self):
        payload = wd.build_card("标题", "**正文**", "脚注")
        self.assertEqual(payload["msg_type"], "interactive")
        self.assertEqual(payload["card"]["header"]["title"]["content"], "标题")
        tags = [e["tag"] for e in payload["card"]["elements"]]
        self.assertIn("div", tags)
        self.assertEqual(tags[-1], "note")
        self.assertEqual(payload["card"]["elements"][0]["text"]["tag"], "lark_md")

    def test_build_text_message(self):
        payload = wd.build_text_message("标题", "正文", "脚注")
        self.assertEqual(payload["msg_type"], "text")
        self.assertIn("正文", payload["content"]["text"])

    def test_send_to_feishu_retries_frequency_limit(self):
        original_post = wd.http_post_json
        original_sleep = wd.time.sleep
        responses = iter(
            [
                {"code": 11232, "msg": "frequency limited"},
                {"code": 0, "msg": "success"},
            ]
        )
        sleeps = []
        wd.http_post_json = lambda *args, **kwargs: next(responses)
        wd.time.sleep = sleeps.append
        try:
            result = wd.send_to_feishu("https://example.invalid/hook", {"msg_type": "text"})
        finally:
            wd.http_post_json = original_post
            wd.time.sleep = original_sleep

        self.assertEqual(result["code"], 0)
        self.assertEqual(sleeps, [30.0])

    def test_send_to_feishu_retries_chat_rate_limit(self):
        original_post = wd.http_post_json
        original_sleep = wd.time.sleep
        responses = iter(
            [
                {"code": 11233, "msg": "chat rate limit"},
                {"code": 0, "msg": "success"},
            ]
        )
        sleeps = []
        wd.http_post_json = lambda *args, **kwargs: next(responses)
        wd.time.sleep = sleeps.append
        try:
            result = wd.send_to_feishu("https://example.invalid/hook", {"msg_type": "text"})
        finally:
            wd.http_post_json = original_post
            wd.time.sleep = original_sleep

        self.assertEqual(result["code"], 0)
        self.assertEqual(sleeps, [30.0])

    def test_send_to_feishu_does_not_retry_other_rejections(self):
        original_post = wd.http_post_json
        original_sleep = wd.time.sleep
        calls = []
        sleeps = []

        def fake_post(*args, **kwargs):
            calls.append((args, kwargs))
            return {"code": 19001, "msg": "invalid signature"}

        wd.http_post_json = fake_post
        wd.time.sleep = sleeps.append
        try:
            with self.assertRaisesRegex(RuntimeError, "code=19001"):
                wd.send_to_feishu("https://example.invalid/hook", {"msg_type": "text"})
        finally:
            wd.http_post_json = original_post
            wd.time.sleep = original_sleep

        self.assertEqual(len(calls), 1)
        self.assertEqual(sleeps, [])


class TestCookieValue(unittest.TestCase):
    def test_reads_named_cookie(self):
        cookie = "SUB=abc; SUBP=def; XSRF-TOKEN=tok123; WBPSESS=x"
        self.assertEqual(wd.cookie_value(cookie, "SUB"), "abc")
        self.assertEqual(wd.cookie_value(cookie, "XSRF-TOKEN"), "tok123")

    def test_does_not_match_a_suffix(self):
        self.assertEqual(wd.cookie_value("MYSUB=abc", "SUB"), "")

    def test_missing_and_empty(self):
        self.assertEqual(wd.cookie_value("SUB=abc", "NOPE"), "")
        self.assertEqual(wd.cookie_value("", "SUB"), "")


class TestBackendSelection(unittest.TestCase):
    def test_forced_mobile(self):
        clients = wd.build_clients(wd.Config(backend="mobile"))
        self.assertEqual([c.name for c in clients], ["m.weibo.cn"])

    def test_forced_pc(self):
        clients = wd.build_clients(wd.Config(backend="pc"))
        self.assertEqual([c.name for c in clients], ["weibo.com"])

    def test_auto_prefers_pc_for_a_desktop_cookie(self):
        cfg = wd.Config(weibo_cookie="SUB=a; XSRF-TOKEN=t; WBPSESS=w")
        self.assertEqual([c.name for c in wd.build_clients(cfg)], ["weibo.com", "m.weibo.cn"])

    def test_auto_prefers_mobile_for_a_mobile_cookie(self):
        cfg = wd.Config(weibo_cookie="_T_WM=abc; SUB=a; MLOGIN=1")
        self.assertEqual([c.name for c in wd.build_clients(cfg)], ["m.weibo.cn", "weibo.com"])

    def test_auto_without_cookie_tries_both(self):
        self.assertEqual(len(wd.build_clients(wd.Config())), 2)

    def test_fetch_posts_falls_back_to_the_second_backend(self):
        cfg = wd.Config(backend="auto")
        marker = [wd.Post(id="42", text="大盘反弹")]

        class Boom:
            name = "first"

            def fetch_since(self, since):
                raise wd.HttpError("nope")

        class Fine:
            name = "second"

            def fetch_since(self, since):
                return marker

        original = wd.build_clients
        wd.build_clients = lambda _cfg: [Boom(), Fine()]
        try:
            posts, backend = wd.fetch_posts(cfg, NOW)
        finally:
            wd.build_clients = original
        self.assertEqual(posts, marker)
        self.assertEqual(backend, "second")

    def test_fetch_posts_raises_when_every_backend_fails(self):
        class Boom:
            name = "only"

            def fetch_since(self, since):
                raise wd.HttpError("nope")

        original = wd.build_clients
        wd.build_clients = lambda _cfg: [Boom()]
        try:
            with self.assertRaises(wd.HttpError) as ctx:
                wd.fetch_posts(wd.Config(), NOW)
        finally:
            wd.build_clients = original
        self.assertIn("WEIBO_COOKIE", str(ctx.exception))


class TestWeiboComToPost(unittest.TestCase):
    def setUp(self):
        self.client = wd.WeiboComClient(wd.Config(uid="1216826604"))

    def test_basic_item(self):
        item = {
            "idstr": "5001",
            "mblogid": "Pabc12",
            "created_at": "Tue Aug 04 09:30:00 +0800 2026",
            "text_raw": "大盘放量反弹，关注600519",
            "text": "<div>ignored</div>",
            "user": {"idstr": "1216826604", "screen_name": "wu2198"},
            "reposts_count": 5,
            "comments_count": 6,
            "attitudes_count": 7,
        }
        post = self.client.to_post(item, now=NOW)
        self.assertEqual(post.id, "5001")
        self.assertEqual(post.bid, "Pabc12")
        self.assertEqual(post.text, "大盘放量反弹，关注600519")
        self.assertEqual(post.url, "https://weibo.com/1216826604/Pabc12")
        self.assertEqual(post.created_at, datetime(2026, 8, 4, 9, 30, tzinfo=wd.CST))
        self.assertEqual((post.reposts, post.comments, post.likes), (5, 6, 7))

    def test_falls_back_to_html_text(self):
        item = {
            "idstr": "1",
            "created_at": "Tue Aug 04 09:30:00 +0800 2026",
            "text": "创业板<br />涨停",
        }
        self.assertEqual(self.client.to_post(item, now=NOW).text, "创业板\n涨停")

    def test_pinned_uses_is_top(self):
        item = {"idstr": "1", "created_at": "Tue Aug 04 09:30:00 +0800 2026", "text_raw": "x", "isTop": 1}
        self.assertTrue(self.client.to_post(item, now=NOW).pinned)

    def test_retweet_uses_mblogid_for_long_text(self):
        item = {
            "idstr": "2",
            "mblogid": "Pmain1",
            "created_at": "Tue Aug 04 09:30:00 +0800 2026",
            "text_raw": "转发说明",
            "retweeted_status": {
                "idstr": "3",
                "mblogid": "Port99",
                "text_raw": "原文内容",
                "isLongText": True,
                "user": {"screen_name": "other"},
            },
        }
        post = self.client.to_post(item, now=NOW)
        self.assertEqual(post.retweet_id, "Port99")
        self.assertTrue(post.retweet_is_long)
        self.assertIn("@other", post.display_text)
        self.assertIn("原文内容", post.display_text)

    def test_xsrf_header_is_derived_from_the_cookie(self):
        client = wd.WeiboComClient(wd.Config(weibo_cookie="SUB=a; XSRF-TOKEN=tok999"))
        headers = client._headers()
        self.assertEqual(headers["x-xsrf-token"], "tok999")
        self.assertIn("Cookie", headers)

    def test_no_cookie_means_no_cookie_header(self):
        headers = wd.WeiboComClient(wd.Config(weibo_cookie=""))._headers()
        self.assertNotIn("Cookie", headers)
        self.assertNotIn("x-xsrf-token", headers)

    def test_rejects_bad_items(self):
        self.assertIsNone(self.client.to_post({"created_at": "Tue Aug 04 09:30:00 +0800 2026"}, now=NOW))
        self.assertIsNone(self.client.to_post({"idstr": "1", "created_at": "zzz"}, now=NOW))


class TestRunPipeline(unittest.TestCase):
    """End-to-end run() with the network stubbed out."""

    def setUp(self):
        self._orig_fetch = wd.fetch_posts
        self._orig_send = wd.send_to_feishu
        self._orig_maintain = wd.maintain_cookie
        self.sent = []

        def fake_send(url, payload, secret="", timeout=20):
            self.sent.append((url, payload))
            return {"code": 0, "msg": "success"}

        wd.send_to_feishu = fake_send
        # Cookie maintenance drives a real browser - keep the suite offline.
        self._orig_maintain = wd.maintain_cookie
        self._orig_try = wd.try_refresh_cookie
        wd.maintain_cookie = lambda cfg: None
        wd.try_refresh_cookie = lambda cfg, reason: False

    def tearDown(self):
        wd.fetch_posts = self._orig_fetch
        wd.send_to_feishu = self._orig_send
        wd.maintain_cookie = self._orig_maintain
        wd.try_refresh_cookie = self._orig_try

    def _cfg(self, **kwargs):
        base = dict(
            feishu_webhook="https://example.invalid/hook",
            dedupe=False,
            summarizer="heuristic",
            request_delay=0.0,
        )
        base.update(kwargs)
        return wd.Config(**base)

    def _post(self, text, pid="1", minutes_ago=60):
        return wd.Post(
            id=pid,
            bid="B" + pid,
            created_at=datetime.now(wd.CST) - timedelta(minutes=minutes_ago),
            text=text,
            url="https://weibo.com/1216826604/B" + pid,
        )

    def test_sends_a_card_with_the_digest(self):
        posts = [
            self._post("大盘放量反弹，600519 走强，建议逢低加仓", pid="1", minutes_ago=90),
            self._post("创业板板块调整，注意风险，适当减仓", pid="2", minutes_ago=30),
        ]
        wd.fetch_posts = lambda cfg, since: (posts, "stub")
        self.assertEqual(wd.run(self._cfg()), 0)
        self.assertEqual(len(self.sent), 1)

        url, payload = self.sent[0]
        self.assertEqual(url, "https://example.invalid/hook")
        self.assertEqual(payload["msg_type"], "interactive")
        blob = json.dumps(payload, ensure_ascii=False)
        self.assertIn("600519", blob)
        self.assertIn("wu2198", blob)
        self.assertIn("stub", blob)
        self.assertIn("不构成投资建议", blob)

    def test_run_maintains_the_cookie_before_fetching(self):
        order = []
        wd.maintain_cookie = lambda cfg: order.append("maintain")

        def fake_fetch(cfg, since):
            order.append("fetch")
            return [self._post("大盘反弹涨停", pid="9", minutes_ago=10)], "stub"

        wd.fetch_posts = fake_fetch
        self.assertEqual(wd.run(self._cfg()), 0)
        self.assertEqual(order, ["maintain", "fetch"])

    def test_manual_cookie_action_is_in_the_successful_digest(self):
        wd.maintain_cookie = lambda cfg: wd.CookieRefreshResult(
            manual_action="运行 `python weibo_feishu_digest.py --login`"
        )
        wd.fetch_posts = lambda cfg, since: (
            [self._post("大盘反弹涨停", pid="10", minutes_ago=10)],
            "stub",
        )

        self.assertEqual(wd.run(self._cfg()), 0)
        self.assertEqual(len(self.sent), 1)
        blob = json.dumps(self.sent[0][1], ensure_ascii=False)
        self.assertIn("需要手动操作", blob)
        self.assertIn("--login", blob)

    def test_manual_cookie_action_overrides_quiet_when_empty(self):
        wd.maintain_cookie = lambda cfg: wd.CookieRefreshResult(
            manual_action="运行 `python weibo_feishu_digest.py --login`"
        )
        wd.fetch_posts = lambda cfg, since: ([], "stub")

        self.assertEqual(wd.run(self._cfg(notify_when_empty=False)), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("--login", json.dumps(self.sent[0][1], ensure_ascii=False))

    def test_fetch_failure_retries_once_after_a_cookie_refresh(self):
        self._orig_try = wd.try_refresh_cookie
        self.addCleanup(setattr, wd, "try_refresh_cookie", self._orig_try)

        attempts = []

        def fake_fetch(cfg, since):
            attempts.append(1)
            if len(attempts) == 1:
                raise wd.HttpError("cookie expired")
            return [self._post("大盘反弹涨停", pid="7", minutes_ago=10)], "stub"

        wd.fetch_posts = fake_fetch
        wd.try_refresh_cookie = lambda cfg, reason: True

        self.assertEqual(wd.run(self._cfg()), 0)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(len(self.sent), 1)

    def test_fetch_failure_reports_when_refresh_is_unavailable(self):
        self._orig_try = wd.try_refresh_cookie
        self.addCleanup(setattr, wd, "try_refresh_cookie", self._orig_try)

        def fake_fetch(cfg, since):
            raise wd.HttpError("cookie expired")

        wd.fetch_posts = fake_fetch
        wd.try_refresh_cookie = lambda cfg, reason: False

        self.assertEqual(wd.run(self._cfg()), 2)
        self.assertEqual(len(self.sent), 1)
        blob = json.dumps(self.sent[0][1], ensure_ascii=False)
        self.assertIn("抓取失败", blob)

    def test_fetch_failure_report_includes_manual_cookie_action(self):
        def fake_fetch(cfg, since):
            raise wd.HttpError("cookie expired")

        wd.fetch_posts = fake_fetch
        wd.try_refresh_cookie = lambda cfg, reason: wd.CookieRefreshResult(
            manual_action="运行 `python weibo_feishu_digest.py --login`"
        )

        self.assertEqual(wd.run(self._cfg()), 2)
        self.assertEqual(len(self.sent), 1)
        blob = json.dumps(self.sent[0][1], ensure_ascii=False)
        self.assertIn("需要手动操作", blob)
        self.assertIn("--login", blob)

    def test_plain_text_mode(self):
        wd.fetch_posts = lambda cfg, since: ([self._post("大盘反弹涨停")], "stub")
        self.assertEqual(wd.run(self._cfg(feishu_use_card=False)), 0)
        self.assertEqual(self.sent[0][1]["msg_type"], "text")

    def test_non_stock_posts_are_filtered_out(self):
        wd.fetch_posts = lambda cfg, since: ([self._post("今天天气不错，出去走走")], "stub")
        self.assertEqual(wd.run(self._cfg()), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("没有抓取到", json.dumps(self.sent[0][1], ensure_ascii=False))

    def test_no_stock_filter_keeps_everything(self):
        wd.fetch_posts = lambda cfg, since: ([self._post("今天天气不错，出去走走")], "stub")
        self.assertEqual(wd.run(self._cfg(stock_filter=False)), 0)
        self.assertIn("天气不错", json.dumps(self.sent[0][1], ensure_ascii=False))

    def test_quiet_when_empty(self):
        wd.fetch_posts = lambda cfg, since: ([], "stub")
        self.assertEqual(wd.run(self._cfg(notify_when_empty=False)), 0)
        self.assertEqual(self.sent, [])

    def test_fetch_failure_reports_to_feishu_and_exits_2(self):
        def boom(cfg, since):
            raise wd.HttpError("cookie expired")

        wd.fetch_posts = boom
        self.assertEqual(wd.run(self._cfg()), 2)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("抓取失败", json.dumps(self.sent[0][1], ensure_ascii=False))

    def test_dry_run_sends_nothing(self):
        wd.fetch_posts = lambda cfg, since: ([self._post("大盘反弹涨停")], "stub")
        self.assertEqual(wd.run(self._cfg(dry_run=True)), 0)
        self.assertEqual(self.sent, [])


class TestUpdateDotenv(unittest.TestCase):
    def test_replaces_an_existing_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, ".env")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("A=1\nWEIBO_COOKIE=old\nB=2\n")
            wd.update_dotenv(path, "WEIBO_COOKIE", "SUB=new; SUBP=x")
            with open(path, "r", encoding="utf-8") as handle:
                content = handle.read()
            self.assertIn("WEIBO_COOKIE=SUB=new; SUBP=x", content)
            self.assertNotIn("WEIBO_COOKIE=old", content)
            self.assertIn("A=1", content)
            self.assertIn("B=2", content)

    def test_appends_a_missing_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, ".env")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("A=1\n")
            wd.update_dotenv(path, "WEIBO_COOKIE", "SUB=new")
            with open(path, "r", encoding="utf-8") as handle:
                content = handle.read()
            self.assertIn("A=1", content)
            self.assertIn("WEIBO_COOKIE=SUB=new", content)

    def test_round_trips_through_the_loader(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, ".env")
            wd.update_dotenv(path, "WEIBO_COOKIE", "SUB=a=b; SUBP=c")
            os.environ.pop("WEIBO_COOKIE", None)
            try:
                wd.load_dotenv(path)
                self.assertEqual(os.environ["WEIBO_COOKIE"], "SUB=a=b; SUBP=c")
            finally:
                os.environ.pop("WEIBO_COOKIE", None)


class TestConfig(unittest.TestCase):
    def test_defaults(self):
        cfg = wd.Config()
        self.assertEqual(cfg.uid, wd.DEFAULT_UID)
        self.assertEqual(cfg.hours, 24.0)
        self.assertTrue(cfg.stock_filter)

    def test_apply_args_overrides(self):
        parser = wd.build_parser()
        args = parser.parse_args(
            ["--hours", "48", "--no-stock-filter", "--dry-run", "--summarizer", "heuristic",
             "--backend", "pc", "--cookie", "SUB=zzz"]
        )
        cfg = wd.apply_args(wd.Config(), args)
        self.assertEqual(cfg.hours, 48.0)
        self.assertFalse(cfg.stock_filter)
        self.assertTrue(cfg.dry_run)
        self.assertEqual(cfg.summarizer, "heuristic")
        self.assertEqual(cfg.backend, "pc")
        self.assertEqual(cfg.weibo_cookie, "SUB=zzz")

    def test_fmt_hours(self):
        self.assertEqual(wd._fmt_hours(24.0), "24")
        self.assertEqual(wd._fmt_hours(1.5), "1.5")

    def test_cookie_maintenance_defaults(self):
        cfg = wd.Config()
        self.assertTrue(cfg.auto_refresh_cookie)
        self.assertGreater(cfg.cookie_refresh_days, cfg.cookie_warn_days)


class TestCookieExpiry(unittest.TestCase):
    """Expiry decoding drives the automatic renewal, so pin it down."""

    def setUp(self):
        self.now = datetime(2026, 8, 4, 16, 0, tzinfo=wcr.CST)

    def test_pairs_parses_a_real_cookie(self):
        pairs = wcr.cookie_pairs("XSRF-TOKEN=abc; SUB=xyz; ALF=02_1788422287;")
        self.assertEqual(pairs["XSRF-TOKEN"], "abc")
        self.assertEqual(pairs["SUB"], "xyz")
        self.assertEqual(pairs["ALF"], "02_1788422287")

    def test_pairs_ignores_junk(self):
        self.assertEqual(wcr.cookie_pairs(""), {})
        self.assertEqual(wcr.cookie_pairs("garbage; ; SUB=1"), {"SUB": "1"})

    def test_expiry_from_prefixed_alf(self):
        expiry = wcr.cookie_expiry("SUB=x; ALF=02_1788422287")
        self.assertIsNotNone(expiry)
        self.assertEqual(expiry.strftime("%Y-%m-%d %H:%M"), "2026-09-03 15:58")

    def test_expiry_from_bare_alf(self):
        self.assertEqual(
            wcr.cookie_expiry("ALF=1788422287"),
            wcr.cookie_expiry("ALF=02_1788422287"),
        )

    def test_expiry_missing_alf(self):
        self.assertIsNone(wcr.cookie_expiry("SUB=x; SUBP=y"))
        self.assertIsNone(wcr.days_left("SUB=x"))

    def test_days_left(self):
        left = wcr.days_left("ALF=02_1788422287", now=self.now)
        self.assertAlmostEqual(left, 30.0, delta=0.1)

    def test_is_expiring(self):
        soon = int((self.now + timedelta(days=3)).timestamp())
        far = int((self.now + timedelta(days=40)).timestamp())
        self.assertTrue(wcr.is_expiring("ALF=02_{}".format(soon)))
        self.assertFalse(wcr.is_expiring("ALF=02_{}".format(far)))
        self.assertFalse(wcr.is_expiring("SUB=no-alf"))

    def test_expiry_note_is_readable(self):
        note = wcr.expiry_note("ALF=02_1788422287", now=self.now)
        self.assertIn("2026-09-03", note)
        self.assertIn("30.0", note)
        self.assertIn("未知", wcr.expiry_note("SUB=x"))

    def test_expiry_note_when_already_expired(self):
        past = int((self.now - timedelta(days=2)).timestamp())
        self.assertIn("过期", wcr.expiry_note("ALF=02_{}".format(past), now=self.now))

    def test_format_cookies_orders_and_filters(self):
        cookies = [
            {"name": "WBPSESS", "value": "w", "domain": ".weibo.com"},
            {"name": "SUB", "value": "s", "domain": ".weibo.com"},
            {"name": "junk", "value": "j", "domain": ".example.com"},
            {"name": "ALF", "value": "a", "domain": ".weibo.com"},
        ]
        out = wcr._format_cookies(cookies)
        self.assertEqual(out, "SUB=s; ALF=a; WBPSESS=w")
        self.assertNotIn("junk", out)

    def test_format_cookies_prefers_the_weibo_domain(self):
        cookies = [
            {"name": "SUB", "value": "sina", "domain": ".sina.com.cn"},
            {"name": "SUB", "value": "weibo", "domain": ".weibo.com"},
        ]
        self.assertEqual(wcr._format_cookies(cookies), "SUB=weibo")


class TestCookieMaintenance(unittest.TestCase):
    """Cookie maintenance must return actionable status without crashing."""

    def setUp(self):
        self.calls = []
        self._orig = wd.try_refresh_cookie
        wd.try_refresh_cookie = lambda cfg, reason: (
            self.calls.append(reason)
            or wd.CookieRefreshResult(manual_action="run --login")
        )

    def tearDown(self):
        wd.try_refresh_cookie = self._orig

    def _cookie_in(self, days):
        ts = int((datetime.now(wcr.CST) + timedelta(days=days)).timestamp())
        return "SUB=x; ALF=02_{}".format(ts)

    def test_fresh_cookie_is_left_alone(self):
        cfg = wd.Config(weibo_cookie=self._cookie_in(25))
        result = wd.maintain_cookie(cfg)
        self.assertEqual(self.calls, [])
        self.assertFalse(result.manual_action)

    def test_every_run_mode_refreshes_a_fresh_cookie(self):
        cfg = wd.Config(
            weibo_cookie=self._cookie_in(25),
            cookie_refresh_every_run=True,
        )
        result = wd.maintain_cookie(cfg)
        self.assertEqual(self.calls, ["每日保活"])
        self.assertIn("--login", result.manual_action)

    def test_expiring_cookie_triggers_refresh_and_returns_manual_action(self):
        cfg = wd.Config(weibo_cookie=self._cookie_in(3), feishu_webhook="https://x")
        result = wd.maintain_cookie(cfg)
        self.assertIn("临近过期", self.calls)
        self.assertIn("--login", result.manual_action)

    def test_failed_refresh_returns_manual_action_outside_warn_window(self):
        cfg = wd.Config(weibo_cookie=self._cookie_in(8), feishu_webhook="https://x")
        result = wd.maintain_cookie(cfg)
        self.assertIn("临近过期", self.calls)
        self.assertIn("--login", result.manual_action)

    def test_dry_run_returns_manual_action_for_console_output(self):
        cfg = wd.Config(weibo_cookie=self._cookie_in(1), feishu_webhook="https://x", dry_run=True)
        result = wd.maintain_cookie(cfg)
        self.assertIn("--login", result.manual_action)

    def test_missing_cookie_asks_for_a_refresh(self):
        result = wd.maintain_cookie(wd.Config(weibo_cookie=""))
        self.assertEqual(self.calls, ["尚未配置 Cookie"])
        self.assertIn("--login", result.manual_action)

    def test_undecodable_cookie_is_not_touched(self):
        result = wd.maintain_cookie(wd.Config(weibo_cookie="SUB=x; no-alf-here"))
        self.assertEqual(self.calls, [])
        self.assertFalse(result.manual_action)

    def test_auto_refresh_can_be_disabled(self):
        wd.try_refresh_cookie = self._orig  # exercise the real guard
        cfg = wd.Config(weibo_cookie=self._cookie_in(1), auto_refresh_cookie=False)
        self.assertFalse(wd.try_refresh_cookie(cfg, "test"))
        self.assertIn("AUTO_REFRESH_COOKIE", wd.try_refresh_cookie(cfg, "test").manual_action)

    def test_manual_action_stays_enabled_when_auto_refresh_is_disabled(self):
        wd.try_refresh_cookie = self._orig  # exercise the real guard
        cfg = wd.Config(
            weibo_cookie=self._cookie_in(1),
            auto_refresh_cookie=False,
            feishu_webhook="https://x",
        )
        result = wd.maintain_cookie(cfg)
        self.assertIn("AUTO_REFRESH_COOKIE", result.manual_action)


if __name__ == "__main__":
    unittest.main(verbosity=2)
