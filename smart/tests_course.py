"""课程展示接口的测试。

覆盖的是**只有真跑起来才会暴露的边界**，不是字段有没有返回：

- 列表只出 online，草稿和已下架都不出现在货架上
- 详情放行 offline（旧链接仍可打开）、但 draft 一律 404
- 404 的 msg 是中文人话，不是 DRF 的英文 ORM 文案
- 三个「可选字段」的全空组合：什么都不填时接口不报错、不出现 "None岁"
- 适龄的三种半填组合（只填下限 / 只填上限 / 都填）
- 时长在整小时与非整小时下的文案
- 价格的整数与零头
- 课程封面的 URL 拼装（空 cover 必须是空串而不是 null）
- 大纲按 order 排序，而不是按 id
"""

from django.test import TestCase

from smart.models import Course, CourseChapter


def make_course(**kw):
    """建一门课，默认已上架。

    默认 status='online' 而不是模型的 'draft'：这个测试文件里
    绝大多数用例关心的是「展示字段怎么拼」，不希望每条都写一遍
    status='online'。需要测状态的用例自己覆盖。
    """
    kw.setdefault('status', 'online')
    return Course.objects.create(**kw)


class CourseListTest(TestCase):
    """列表接口的过滤口径"""

    def setUp(self):
        self.online = make_course(name='已上架课', summary='简介')
        self.offline = make_course(name='已下架课', status='offline')
        self.draft = make_course(name='草稿课', status='draft')

    def test_only_online_in_list(self):
        r = self.client.get('/smart/courses/')
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body['code'], 100)
        names = [x['name'] for x in body['courses']]
        self.assertIn('已上架课', names)
        self.assertNotIn('已下架课', names)
        self.assertNotIn('草稿课', names)

    def test_empty_list_is_ok_not_error(self):
        """一门课都没上架时返回空数组，不是 404 也不是 500"""
        Course.objects.all().delete()
        r = self.client.get('/smart/courses/')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()['courses'], [])

    def test_list_does_not_carry_intro_or_chapters(self):
        """列表不带长文本：一屏 6 张卡，每张挂几百字介绍会白花流量"""
        make_course(name='带介绍的课', intro='很长' * 500)
        r = self.client.get('/smart/courses/')
        row = [x for x in r.json()['courses'] if x['name'] == '带介绍的课'][0]
        self.assertNotIn('intro', row)
        self.assertNotIn('chapters', row)

    def test_order_by_id(self):
        """列表按 id 升序，保证多次请求顺序一致（否则前端横滑位置会跳）"""
        make_course(name='后面的课')
        r = self.client.get('/smart/courses/')
        ids = [x['id'] for x in r.json()['courses']]
        self.assertEqual(ids, sorted(ids))


class CourseDetailTest(TestCase):
    """详情接口：谁能打开、打开后看到什么"""

    def test_online_detail_ok(self):
        c = make_course(name='正常课')
        r = self.client.get(f'/smart/courses/{c.id}/')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()['course']['name'], '正常课')

    def test_offline_detail_still_openable(self):
        """**已下架必须还能打开。**

        家长可能把课程转发到群里，机构下架后那个链接还在。
        详情也 404 的话，家长看到「课程不存在」，会以为链接坏了或被骗了，
        而不是「这门课不开了」。
        """
        c = make_course(name='下架课', status='offline')
        r = self.client.get(f'/smart/courses/{c.id}/')
        self.assertEqual(r.status_code, 200)
        body = r.json()['course']
        self.assertEqual(body['status'], 'offline')
        # 前端靠 status 决定要不要显示「已下架」提示条
        self.assertEqual(body['status_label'], '已下架')

    def test_draft_is_404(self):
        """草稿连「存在」这个事实都不该暴露"""
        c = make_course(name='草稿课', status='draft')
        r = self.client.get(f'/smart/courses/{c.id}/')
        self.assertEqual(r.status_code, 404)

    def test_missing_id_is_404_with_chinese_msg(self):
        """404 的文案必须是给人看的中文

        DRF 默认的 Http404 文案是 "No Course matches the given query."，
        会被 exceptions.custom_exception_handler 原样塞进 msg。
        家长在详情页看到这句英文，比看到一片空白更糟。
        """
        r = self.client.get('/smart/courses/999999/')
        self.assertEqual(r.status_code, 404)
        msg = r.json()['msg']
        self.assertNotIn('No Course', msg)
        self.assertNotIn('query', msg)
        self.assertIn('课程', msg)

    def test_draft_and_missing_have_same_msg(self):
        """草稿和不存在必须说同一句话

        分开说（「该课程还在编辑中」）等于告诉外人
        「这里有个草稿，改天再来」。
        """
        draft = make_course(name='草稿课', status='draft')
        r1 = self.client.get(f'/smart/courses/{draft.id}/')
        r2 = self.client.get('/smart/courses/999999/')
        self.assertEqual(r1.json()['msg'], r2.json()['msg'])

    def test_chapters_ordered_by_order_not_id(self):
        """大纲按 order 排，不是按创建顺序

        运营在后台插了一节到最前面（order=0）时，如果按 id 排，
        它会跑到最后 —— 家长看到的大纲顺序是乱的。
        """
        c = make_course(name='有大纲的课')
        CourseChapter.objects.create(course=c, order=3, title='第三节')
        CourseChapter.objects.create(course=c, order=1, title='第一节')
        CourseChapter.objects.create(course=c, order=2, title='第二节')
        r = self.client.get(f'/smart/courses/{c.id}/')
        titles = [x['title'] for x in r.json()['course']['chapters']]
        self.assertEqual(titles, ['第一节', '第二节', '第三节'])

    def test_chapter_does_not_leak_course_id(self):
        """每节都带 course id 是冗余：前端从详情进来必然知道是哪门课"""
        c = make_course(name='课')
        CourseChapter.objects.create(course=c, order=1, title='一')
        row = self.client.get(f'/smart/courses/{c.id}/').json()['course']['chapters'][0]
        self.assertNotIn('course', row)
        self.assertNotIn('order', row)


class CourseLabelTest(TestCase):
    """后端拼好的展示文案 —— 前端不再写格式化函数"""

    def _labels(self, course):
        return self.client.get(f'/smart/courses/{course.id}/').json()['course']

    def test_all_optional_fields_empty(self):
        """什么都不填时，四个 label 都是空串，不是 None、不是 'None岁'"""
        c = make_course(name='空课')
        body = self._labels(c)
        for key in ('age_label', 'duration_label', 'price_label'):
            self.assertEqual(body[key], '', f'{key} 应为空串')
        self.assertEqual(body['cover'], '')
        self.assertIsNone(body['lessons'])

    def test_age_label_four_combinations(self):
        """适龄的四种填法

        只填下限是真实存在的（「8岁以上、上不封顶」的进阶课）。
        硬拼 f'{min}-{max}' 会得到「8-None岁」。
        """
        cases = [
            (6, 9, '6-9岁'),
            (8, None, '8岁以上'),
            (None, 12, '12岁以下'),
            (None, None, ''),
        ]
        for lo, hi, expect in cases:
            c = make_course(name=f'适龄{lo}-{hi}', age_min=lo, age_max=hi)
            self.assertEqual(self._labels(c)['age_label'], expect,
                             f'min={lo} max={hi}')

    def test_duration_label(self):
        """整小时说「2小时」，非整小时保留分钟

        「每次 120 分钟」要在心里做一次除法，「每次 2 小时」不用。
        但 90 分钟说成「1.5 小时」又要再算一次，所以拆成「1小时30分钟」。
        """
        cases = [
            (45, '45分钟'),
            (60, '1小时'),
            (90, '1小时30分钟'),
            (120, '2小时'),
            (150, '2小时30分钟'),
            (None, ''),
        ]
        for minutes, expect in cases:
            c = make_course(name=f'时长{minutes}', duration_min=minutes)
            self.assertEqual(self._labels(c)['duration_label'], expect,
                             f'duration_min={minutes}')

    def test_price_label(self):
        """价格留空即不显示；整数不带 .00，有零头保留两位"""
        cases = [
            (None, ''),
            (0, '¥0'),
            (1980, '¥1980'),
            ('1980.50', '¥1980.50'),
            ('1980.00', '¥1980'),
        ]
        for price, expect in cases:
            c = make_course(name=f'价格{price}', price=price)
            self.assertEqual(self._labels(c)['price_label'], expect,
                             f'price={price}')

    def test_price_zero_is_not_hidden(self):
        """价格填 0 是「免费」，不是「没填」

        用 `if not price` 判断的话 0 会被当成空值，免费课的价格消失。
        这正是 seed 命令里 _is_empty 用 `value is None or value == ''`
        而不是 `not value` 的原因。
        """
        c = make_course(name='免费课', price=0)
        self.assertEqual(self._labels(c)['price_label'], '¥0')
