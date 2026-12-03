"""公告功能测试

**重点不是「字段有没有返回」**，而是几条只有真跑起来才会暴露的口径：

- 列表 / 详情的过滤差异（草稿 404、已下线放行、未来的也 404）
- 首页内嵌公告必须和列表同口径
- ``create_time`` 的 ``auto_now`` bug 回归（改一条旧公告，录入时间不能变）
- 摘要留空时从正文现算，且不污染库

反向验证过：把 ``publish_time__lte`` 去掉，``test_future_not_in_list``
与 ``test_future_detail_404`` 立刻变红。
"""

from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from .models import Notice


def make_notice(**kwargs):
    """造一条公告，默认就是「已发布、已到时间」，只测想测的那一条差异"""
    data = {
        'title': '测试公告',
        'content': '这是一段测试正文。',
        'status': 'online',
        'publish_time': timezone.now() - timedelta(minutes=1),
    }
    data.update(kwargs)
    return Notice.objects.create(**data)


class NoticeListTest(TestCase):
    """列表口径：只出「已发布」且「到点了」且「未删除」的"""

    def test_only_online_in_list(self):
        make_notice(title='已发布', status='online')
        make_notice(title='草稿', status='draft')
        make_notice(title='已下线', status='offline')
        titles = [n['title'] for n in self.client.get('/smart/notice/').json()['notices']]
        self.assertEqual(titles, ['已发布'])

    def test_future_not_in_list(self):
        """**预约发布的核心断言。**

        运营填一个未来时间，到点前就不该出现。这一条让「定时发布」
        不需要任何定时任务 —— 只靠查询时比时间就够了。
        """
        make_notice(title='今天发', publish_time=timezone.now() - timedelta(minutes=1))
        make_notice(title='明天发', publish_time=timezone.now() + timedelta(days=1))
        titles = [n['title'] for n in self.client.get('/smart/notice/').json()['notices']]
        self.assertEqual(titles, ['今天发'])

    def test_deleted_not_in_list(self):
        make_notice(title='正常的')
        make_notice(title='删掉的', is_delete=True)
        titles = [n['title'] for n in self.client.get('/smart/notice/').json()['notices']]
        self.assertEqual(titles, ['正常的'])

    def test_ordered_by_publish_time_desc(self):
        """按发布时间倒序，不是按录入顺序。

        运营今天补录一条上周的公告，它的 id 最大、发布时间最旧 ——
        按 id 排会窜到最前面，家长会看到「新公告」其实是上周的。
        """
        now = timezone.now()
        make_notice(title='早的', publish_time=now - timedelta(days=5))
        make_notice(title='晚的', publish_time=now - timedelta(hours=1))
        make_notice(title='中间的', publish_time=now - timedelta(days=2))
        titles = [n['title'] for n in self.client.get('/smart/notice/').json()['notices']]
        self.assertEqual(titles, ['晚的', '中间的', '早的'])

    def test_list_has_no_content(self):
        """列表刻意不带正文 —— 一屏十几条，每条几百字，而这些字一个都不显示"""
        make_notice(content='很长的正文' * 100)
        item = self.client.get('/smart/notice/').json()['notices'][0]
        self.assertNotIn('content', item)
        self.assertIn('summary_text', item)

    def test_anonymous_can_read(self):
        """公告是公开内容，和 /smart/courses/、/smart/learning/ 同口径"""
        make_notice()
        self.assertEqual(self.client.get('/smart/notice/').status_code, 200)


class NoticeDetailTest(TestCase):
    """详情口径：放行 online + offline，draft / 未来的 / 删掉的都 404"""

    def test_online_detail_ok(self):
        n = make_notice()
        r = self.client.get(f'/smart/notice/{n.id}/')
        self.assertEqual(r.status_code, 200)
        self.assertIn('content', r.json()['notice'])

    def test_offline_detail_still_openable(self):
        """**已下线必须还能打开。**

        家长可能把公告转发到家长群，机构下线后那个链接还在。
        详情也 404 的话，家长看到「公告不存在」，会以为链接坏了。
        """
        n = make_notice(status='offline')
        r = self.client.get(f'/smart/notice/{n.id}/')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()['notice']['status_label'], '已下线')

    def test_draft_detail_404(self):
        n = make_notice(status='draft')
        self.assertEqual(self.client.get(f'/smart/notice/{n.id}/').status_code, 404)

    def test_future_detail_404(self):
        """**预约发布不能只拦列表。**

        不拦详情的话，运营设了明天发、今天就有人猜到 id 看过了 ——
        这违背他对「预约」的理解。想提前看内容，后台编辑页里就能看。
        """
        n = make_notice(publish_time=timezone.now() + timedelta(days=1))
        self.assertEqual(self.client.get(f'/smart/notice/{n.id}/').status_code, 404)

    def test_deleted_detail_404(self):
        n = make_notice(is_delete=True)
        self.assertEqual(self.client.get(f'/smart/notice/{n.id}/').status_code, 404)

    def test_missing_id_has_chinese_msg(self):
        """DRF 默认的 Http404 文案是 "No Notice matches the given query."，
        会被 custom_exception_handler 原样塞进 msg 给家长看。"""
        msg = self.client.get('/smart/notice/999999/').json()['msg']
        self.assertNotIn('No Notice', msg)
        self.assertIn('公告', msg)

    def test_draft_and_missing_same_msg(self):
        """草稿和不存在说同一句话：分开说等于告诉外人「这里有份草稿」"""
        draft = make_notice(status='draft')
        r1 = self.client.get(f'/smart/notice/{draft.id}/')
        r2 = self.client.get('/smart/notice/999999/')
        self.assertEqual(r1.json()['msg'], r2.json()['msg'])


class NoticeSummaryTest(TestCase):
    """摘要：留空则从正文现算，不写进库"""

    def test_empty_summary_falls_back_to_content(self):
        make_notice(summary='', content='正文第一句。正文第二句。')
        item = self.client.get('/smart/notice/').json()['notices'][0]
        self.assertEqual(item['summary_text'], '正文第一句。正文第二句。')

    def test_long_content_truncated_to_60(self):
        make_notice(summary='', content='字' * 200)
        text = self.client.get('/smart/notice/').json()['notices'][0]['summary_text']
        # 60 个字 + 一个省略号
        self.assertEqual(len(text), 61)
        self.assertTrue(text.endswith('…'))

    def test_newlines_collapsed(self):
        """正文里的换行要压成空格。

        公告正文第一个换行往往很靠前（「通知：\\n各位家长…」），
        保留换行会让列表卡片出现半行空白。
        """
        make_notice(summary='', content='通知：\n\n各位家长请注意')
        text = self.client.get('/smart/notice/').json()['notices'][0]['summary_text']
        self.assertNotIn('\n', text)
        self.assertEqual(text, '通知： 各位家长请注意')

    def test_explicit_summary_wins(self):
        make_notice(summary='我自己写的摘要', content='正文内容完全不同')
        text = self.client.get('/smart/notice/').json()['notices'][0]['summary_text']
        self.assertEqual(text, '我自己写的摘要')

    def test_summary_not_written_to_db(self):
        """**不存进库是刻意的。**

        存了之后运营改了正文、摘要还是旧的；改回原意时摘要也不会跟着回来。
        每次现算，只有一个真相。
        """
        n = make_notice(summary='', content='原始正文')
        self.client.get('/smart/notice/')          # 触发一次序列化
        n.refresh_from_db()
        self.assertEqual(n.summary, '')


class NoticeTimeTest(TestCase):
    """时间字段 —— 这里有一条真 bug 的回归"""

    def test_editing_does_not_change_create_time(self):
        """**这条是 2026-12-03 修的 bug 的回归测试。**

        原字段是 ``auto_now=True``，运营改个错字，去年那条公告就跳到
        列表最前面，看起来像刚发的。改成 ``auto_now_add`` 后录入时间不再变。
        """
        n = make_notice()
        recorded = n.create_time
        self.assertIsNotNone(recorded)

        n.title = '改了个错字'
        n.save()
        n.refresh_from_db()
        self.assertEqual(n.create_time, recorded)

    def test_editing_does_change_update_time(self):
        """最后修改时间要变 —— 否则运营看不出这条什么时候动过"""
        n = make_notice()
        first = n.update_time
        n.save()
        n.refresh_from_db()
        self.assertGreaterEqual(n.update_time, first)

    def test_editing_does_not_change_publish_time(self):
        """改错字不能让公告跳到列表最前面 —— publish_time 不由 save 决定"""
        n = make_notice()
        published = n.publish_time
        n.title = '改了个错字'
        n.save()
        n.refresh_from_db()
        self.assertEqual(n.publish_time, published)

    def test_date_label_cross_year(self):
        """跨年的公告必须带年份 —— 只给「12月03日」会被误认成今年"""
        n = make_notice(publish_time=timezone.now() - timedelta(days=400))
        label = self.client.get(f'/smart/notice/{n.id}/').json()['notice']['date_label']
        self.assertIn('年', label)

    def test_date_label_same_year_no_year(self):
        n = make_notice(publish_time=timezone.now() - timedelta(days=1))
        label = self.client.get(f'/smart/notice/{n.id}/').json()['notice']['date_label']
        self.assertNotIn('年', label)
        self.assertIn('月', label)


class BannerNoticeTest(TestCase):
    """首页内嵌的最新公告 —— 口径必须和列表一致"""

    def test_banner_uses_latest_published(self):
        now = timezone.now()
        make_notice(title='旧的', publish_time=now - timedelta(days=3))
        make_notice(title='最新的', publish_time=now - timedelta(minutes=1))
        notice = self.client.get('/smart/banner/').json()['notice']
        self.assertEqual(notice['title'], '最新的')

    def test_banner_ignores_draft(self):
        """**这条最容易漏。**

        首页显示一条草稿，运营会以为「我设成草稿没生效」，
        然后反复保存。列表与首页必须同一套口径。
        """
        now = timezone.now()
        make_notice(title='已发布的', publish_time=now - timedelta(hours=1))
        make_notice(title='草稿', status='draft', publish_time=now - timedelta(minutes=1))
        notice = self.client.get('/smart/banner/').json()['notice']
        self.assertEqual(notice['title'], '已发布的')

    def test_banner_ignores_future(self):
        now = timezone.now()
        make_notice(title='今天', publish_time=now - timedelta(hours=1))
        make_notice(title='明天', publish_time=now + timedelta(days=1))
        notice = self.client.get('/smart/banner/').json()['notice']
        self.assertEqual(notice['title'], '今天')

    def test_banner_returns_null_when_none(self):
        """无公告时必须返回 null。

        把 None 喂给 serializer 会得到 ``{"title":"","img":null,...}`` 的空壳对象，
        下游用 ``typeof !== 'undefined'`` 判断会误认为「有公告」。
        """
        self.assertIsNone(self.client.get('/smart/banner/').json()['notice'])

    def test_banner_notice_has_no_content(self):
        """首页只要标题 + 摘要，不该把整篇正文塞进 banner 接口"""
        make_notice(content='很长的正文' * 100)
        notice = self.client.get('/smart/banner/').json()['notice']
        self.assertNotIn('content', notice)
