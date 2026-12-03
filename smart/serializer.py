import re

from django.db.models import Sum
from django.utils import timezone
from rest_framework import serializers

from .models import Banner, Course, CourseChapter, LearningPost, Notice

# 中国大陆手机号：1 开头，第二位 3-9，共 11 位
MOBILE_REGEX = r'^1[3-9]\d{9}$'


class BannerSerializer(serializers.ModelSerializer):
    """轮播图表序列化类

    字段显式列出而不是 `fields = '__all__'`：
    一来 `is_delete` 这类内部字段不该顺带暴露给前端，
    二来将来给模型加字段时不会「自动泄漏」到接口上。

    `create_time` 显式指定 format：`USE_TZ=True` 之后默认会输出
    `2026-04-10T14:32:49.786000+08:00` 这种带时区的 ISO 串，
    前端如果要自己解析会很别扭。统一成 `YYYY-MM-DD`，
    与 NoticeListSerializer 保持一致。
    """

    class Meta:
        model = Banner
        fields = ['id', 'img', 'order', 'create_time']
        extra_kwargs = {
            'create_time': {'format': '%Y-%m-%d'},
        }


class NoticeListSerializer(serializers.ModelSerializer):
    """公告列表项

    **刻意不带 ``content``。** 一屏十几条公告，每条正文几百字，
    响应体轻易上百 KB，而列表里一个字都不显示 —— 只显示摘要和标题。
    点进详情才拿全文。

    ``img`` 输出绝对地址（``build_absolute_uri``）：小程序里 ``<image>``
    拿到相对路径会当成项目内文件去找，图片必然裂。
    """

    img = serializers.SerializerMethodField()
    summary_text = serializers.SerializerMethodField()
    date_label = serializers.SerializerMethodField()

    class Meta:
        model = Notice
        fields = ['id', 'title', 'summary_text', 'img',
                  'date_label', 'status', 'publish_time']
        read_only_fields = fields

    def get_img(self, obj):
        if not obj.img:
            # 空串而不是 None：前端 WXML 里判真假，
            # 返回 None 时 `notice.img === ''` 这类判断会失效
            return ''
        try:
            return self.context['request'].build_absolute_uri(obj.img.url)
        except (KeyError, ValueError):
            return ''

    def get_summary_text(self, obj):
        """摘要留空则从正文自动截取前 60 字

        **不存进库**是刻意的：存了之后运营改了正文、摘要还是旧的；
        改回原意时摘要也不会跟着回来。每次根据 content 现算，
        只有一个真相。

        截取时把换行压成空格 —— 正文里第一个换行往往在很靠前的位置
        （比如「通知：\\n各位家长…」），保留换行会让列表卡片出现半行空白。
        """
        if obj.summary:
            return obj.summary
        text = re.sub(r'\s+', ' ', (obj.content or '')).strip()
        if len(text) <= 60:
            return text
        return text[:60] + '…'

    def get_date_label(self, obj):
        """「12月03日」/ 跨年时带年份「2025年12月03日」

        和 LearningPost 的 ``10月18日`` 同一套口径。但公告比动态活得久 ——
        早期公告可能放一年以上，只给月日会让人误以为是今年的。
        这里按当前年份判断，跨年补上年份。
        """
        if not obj.publish_time:
            return ''
        # USE_TZ=True，库里是 UTC aware datetime，必须先转本地时区再取月日。
        # 直接取 .month/.day 在北京时间凌晨 0~8 点会退到前一天。
        local = timezone.localtime(obj.publish_time)
        if local.year != timezone.localtime().year:
            return f'{local.year}年{local.month:02d}月{local.day:02d}日'
        return f'{local.month:02d}月{local.day:02d}日'


class NoticeDetailSerializer(NoticeListSerializer):
    """公告详情

    继承列表序列化器而不是重写：两个接口的标题、摘要、日期格式必须一致，
    否则从列表点进详情时会出现「日期少了个零」这类细微不一致 ——
    用户说不清哪里怪，但会觉得页面在跳。
    """

    class Meta(NoticeListSerializer.Meta):
        fields = NoticeListSerializer.Meta.fields + ['content', 'status_label']
        read_only_fields = fields

    status_label = serializers.CharField(source='get_status_display', read_only=True)


class LearningPostSerializer(serializers.ModelSerializer):
    """首页学习动态序列化类

    **字段名故意和模型不一样，不要"修正"成 course_name / create_time。**

    前端 ``pages/index/index.js`` 里 ``daily_list`` 的假数据结构是：

        { id, date, course, theme, title, content }

    直接沿用这套键名，前端接接口时只改「数据从哪来」，卡片版式一行都不用动。
    如果这里输出 ``course_name``，前端每张卡片都要写 ``item.course_name``，
    而收藏/分享/埋点那几处又用的是 ``item.course``，改漏一处就是空白。

    ``date`` 输出 ``10月18日`` 这种中文短格式，而不是 ``2026-10-18``。
    理由同上：这是首页卡片上直接显示给人看的文案，格式对齐就不必在前端
    再写一层 formatDate。

    **跨年补年份（2026-11-27 改）**：原来注释写的是「跨年会丢年份，
    但上课日常只看近期内容」，这句在「只看 3 条」的时代成立 ——
    3 条卡最多回溯一两周，永远碰不到去年。改成无限滚动之后不成立了：
    家长一直往下滑就能翻到去年，「10月18日」到底是今年还是去年的，
    卡片上根本看不出来。
    现在按「今年省略年份、往年补全年份」输出，近期版面一个字没变，
    翻到历史内容时自动变成 ``2025年10月18日``。
    """

    course = serializers.CharField(source='course_name', read_only=True)
    date = serializers.SerializerMethodField()

    class Meta:
        model = LearningPost
        fields = ['id', 'title', 'course', 'content', 'img', 'theme', 'date']
        read_only_fields = fields

    def get_date(self, obj) -> str:
        # USE_TZ=True 时 create_time 是 UTC 的 aware datetime，
        # 直接用它的 month/day 会在凌晨 0~8 点算成前一天。
        # 必须 localtime 到 Asia/Shanghai 再取日期。
        local = timezone.localtime(obj.create_time)
        if local.year == timezone.localtime().year:
            return f'{local.month}月{local.day}日'
        return f'{local.year}年{local.month}月{local.day}日'


class SendSmsSerializer(serializers.Serializer):
    """发送验证码的入参。"""

    mobile = serializers.RegexField(
        MOBILE_REGEX,
        error_messages={'invalid': '手机号格式不正确'},
    )


class LoginSerializer(serializers.Serializer):
    """双入口登录的入参。

    两种形态共用一个接口：
    - 手机号登录：``{mobile, code}``
    - 微信静默登录：``{wx_code}``

    用 ``wx_code`` 而不是 ``code`` 命名微信凭证，是为了避免和验证码混在一起 ——
    两者都叫 code 的话，请求体里出现一个 code 根本分不清是哪种登录。
    """

    mobile = serializers.CharField(required=False, allow_blank=True, default='')
    code = serializers.CharField(required=False, allow_blank=True, default='')
    wx_code = serializers.CharField(required=False, allow_blank=True, default='')

    def validate(self, attrs):
        mobile = attrs.get('mobile', '').strip()
        code = attrs.get('code', '').strip()
        wx_code = attrs.get('wx_code', '').strip()

        if wx_code:
            # 微信登录：不需要手机号与验证码
            return {'mode': 'wechat', 'wx_code': wx_code}

        if not mobile:
            raise serializers.ValidationError({'mobile': '请输入手机号'})

        if not re.match(MOBILE_REGEX, mobile):
            raise serializers.ValidationError({'mobile': '手机号格式不正确'})

        if not code:
            raise serializers.ValidationError({'code': '请输入验证码'})

        return {'mode': 'mobile', 'mobile': mobile, 'code': code}


class BindMobileSerializer(serializers.Serializer):
    """微信登录后补手机号。"""

    mobile = serializers.RegexField(
        MOBILE_REGEX,
        error_messages={'invalid': '手机号格式不正确'},
    )


class UpdateProfileSerializer(serializers.Serializer):
    """修改昵称 / 头像。两个字段都可选，只传一个就只改一个。

    为什么不用 ModelSerializer：
    这里只允许改 nickname 和 avatar 两个字段，openid / mobile / role
    绝不能让客户端碰。Serializer 白名单比 ModelSerializer 的 exclude 更安全。

    avatar 用 ImageField 而不是 FileField —— DRF 会在这里做一次
    「是不是图片」的校验。自定义的 avatar_service 还会再验一次并压缩，
    两层都留着：DRF 这层先挡掉明显的非图片，减少 Pillow 被无效数据喂的概率。
    """

    nickname = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=32,
        error_messages={
            'max_length': '昵称最多 32 个字',
        },
    )
    avatar = serializers.ImageField(
        required=False,
        # DRF 默认报「请上传有效图片。您上传的该文件不是图片或者图片已经损坏。」
        # 这句是英文机翻，语病明显。换成正常中文。
        error_messages={
            'invalid': '这个文件不是有效的图片，请换一张',
            'no_name': '图片文件名缺失，请重新选择',
        },
    )

    def validate_nickname(self, value: str) -> str:
        value = value.strip()
        if not value:
            raise serializers.ValidationError('昵称不能为空')
        return value

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError('请提供要修改的昵称或头像')
        return attrs


# ============================================================
# 教务：课表 / 课时
# ============================================================


class ScheduleItemSerializer(serializers.Serializer):
    """课表的一条：某个孩子的某个班，在周几、几点上课。

    **这不是 ModelSerializer，是手写的。**
    因为一条课表要跨 ``ClassSession → CourseClass → Course`` 三张表，
    而 ``ClassSession`` 是主体，直接用它会输出一堆内部 id，
    前端还得自己再去拼课程名。手写反而更短更直白。

    一个 ``Enrollment``（报名）对应一个班，一个班可有 N 个时段，
    所以同一个孩子会按「时段数」展开成多条，``student_id`` 会重复。
    前端按 ``weekday`` 分组即可，不必自己去重。
    """

    student_id = serializers.IntegerField(source='student.id')
    student_name = serializers.CharField(source='student.name')
    class_id = serializers.IntegerField(source='course_class.id')
    class_name = serializers.CharField(source='course_class.name')
    course_name = serializers.CharField(source='course_class.course.name')
    teacher = serializers.CharField(source='course_class.teacher')
    room = serializers.CharField(source='course_class.room')

    # 时段本身的信息。session_id 前端用不到，但调试时能对上后台，
    # 且将来做「临时调课」需要它定位具体时段，先留着。
    session_id = serializers.IntegerField(source='id')
    weekday = serializers.IntegerField()
    weekday_label = serializers.CharField(source='get_weekday_display')
    start_time = serializers.TimeField(format='%H:%M')
    end_time = serializers.TimeField(format='%H:%M')
    status = serializers.CharField()
    status_label = serializers.CharField(source='get_status_display')

    # 代课教师：为空表示按正常安排上课，非空时前端要把主教师划掉显示代课人
    substitute_teacher = serializers.CharField()


class HourItemSerializer(serializers.Serializer):
    """课时的一条：某个孩子某个班的额度与消耗。

    **剩余课时不读数据库列，实时用流水汇总算。**
    ``remain`` 由 view 层算好塞进来 —— 这里用 ``SerializerMethodField``
    也行，但那样 N 个报名要发 N 次聚合查询；view 里一次 ``annotate``
    就够，这里只负责字段整形。

    ``remain_percent`` 是给前端进度条用的百分比（0~100 的整数）。
    放在后端算的理由：前端拿到 ``remain`` / ``total`` 之后还要处理
    ``total=0`` 的除零，而这是必然会出现的（报名时忘填额度）。
    """

    enrollment_id = serializers.IntegerField(source='id')
    student_id = serializers.IntegerField(source='student.id')
    student_name = serializers.CharField(source='student.name')
    class_id = serializers.IntegerField(source='course_class.id')
    class_name = serializers.CharField(source='course_class.name')
    course_name = serializers.CharField(source='course_class.course.name')

    total = serializers.IntegerField(source='total_hours')
    used = serializers.SerializerMethodField()
    remain = serializers.SerializerMethodField()
    remain_percent = serializers.SerializerMethodField()
    unit_label = serializers.CharField()
    status = serializers.CharField()
    status_label = serializers.CharField(source='get_status_display')

    def _sum(self, obj):
        # view 层已经 annotate 过 _sum_delta，避免 N+1 查询。
        # 取不到时（比如单独调用这个 serializer）退回实时聚合。
        total = getattr(obj, '_sum_delta', None)
        if total is None:
            total = obj.hour_logs.aggregate(s=Sum('delta'))['s'] or 0
        return total

    def get_used(self, obj):
        # 流水里消课是负数，展示时要翻成正数「已用 4 课时」
        return -self._sum(obj)

    def get_remain(self, obj):
        return obj.total_hours + self._sum(obj)

    def get_remain_percent(self, obj):
        remain = obj.total_hours + self._sum(obj)
        if not obj.total_hours:
            # 额度为 0 时没有「进度」可言，给 0 而不是除零崩掉
            return 0
        pct = round(remain / obj.total_hours * 100)
        # 超额消课（remain 为负）时进度条要贴底，不能出现负宽度
        return max(0, min(100, pct))


class LessonRecordSerializer(serializers.Serializer):
    """一条消课记录：什么时候、上了哪节课、扣了多少。

    **这是给家长看「签到记录」用的，不是账本全貌。**
    只暴露 ``reason='consumed'`` 的流水，充值/冲正/调整不出现在这里 ——
    家长关心「孩子上了哪些课」，不是「账怎么平的」。
    冲正造成的课时变动仍会体现，因为消课记录总额变了。

    撤销过的记录照样返回，带 ``is_revoked`` 标记。理由同课时页：
    家长如果看到「11月25日 扣了 1 课时」后来消失了，会以为系统在偷偷改账；
    保留下来并标「已撤销」，他能自己对上。
    """

    id = serializers.IntegerField()
    student_id = serializers.IntegerField(source='enrollment.student.id')
    student_name = serializers.CharField(source='enrollment.student.name')
    class_name = serializers.CharField(source='enrollment.course_class.name')
    course_name = serializers.CharField(source='enrollment.course_class.course.name')

    delta = serializers.IntegerField()
    lesson_date = serializers.DateField(format='%Y-%m-%d')
    # 上课时间只取开始时刻：家长要的是「几点上的课」，
    # 结束时间在这一页没信息量，反而让每行更长
    start_time = serializers.SerializerMethodField()
    weekday_label = serializers.SerializerMethodField()

    is_revoked = serializers.BooleanField()
    operator = serializers.CharField()
    # 记录时间 = 老师点签到的时刻，与 lesson_date（上课那天）可能不同：
    # 补签现象很常见，两个时间都给出，家长才看得出「今天补了上周的课」
    create_time = serializers.DateTimeField(format='%Y-%m-%d %H:%M')

    def get_start_time(self, obj):
        if not obj.session:
            # 手工调整的消课可能没挂时段
            return ''
        return obj.session.start_time.strftime('%H:%M')

    def get_weekday_label(self, obj):
        if not obj.session:
            return ''
        return obj.session.get_weekday_display()


# ============================================================
# 课程展示（小程序「课程」页，匿名可读）
# ============================================================


class CourseChapterSerializer(serializers.ModelSerializer):
    """课程大纲的一节

    不输出 ``course``（外键）：前端从详情页进来，它必然知道自己看的是哪门课，
    每节都带一遍课程 id 是纯粹的冗余。``order`` 也不输出 ——
    数组顺序已经是答案，再给一个数字只会让前端犹豫「按哪个排」。
    """

    class Meta:
        model = CourseChapter
        fields = ['id', 'title', 'content']
        read_only_fields = fields


class CourseListSerializer(serializers.ModelSerializer):
    """课程列表的一张卡

    **这个序列化器刻意不带 ``intro`` 和大纲。**
    列表一屏 6 张卡，每张都挂上几百字的介绍和十几节大纲，
    响应体轻松上几十 KB，而这 99% 的字一个都不显示 ——
    列表卡上只有课程名、一句简介、几个 chip。

    标签全部在后端拼好（``age_label`` / ``duration_label`` / ``price_label``），
    与 ``LearningPostSerializer`` 的 ``date`` 输出「10月18日」是同一个思路：
    这是直接显示给人看的文案，前端再写一层 format 只会多一处要改的地方。

    ``cover`` 用 ``SerializerMethodField`` 而不是让 ImageField 自动转绝对 URL：
    图在开发库里有、生产库可能还没上传，``cover`` 为空时自动转 URL
    会得到 ``None``；更麻烦的是当记录是「本机绝对路径」时不同环境拼出来的
    域名不一样。这里统一走 ``request.build_absolute_uri``，
    与 ``BannerSerializer`` / ``LearningPostSerializer`` 的行为保持一致。
    """

    cover = serializers.SerializerMethodField()
    age_label = serializers.SerializerMethodField()
    duration_label = serializers.SerializerMethodField()
    price_label = serializers.SerializerMethodField()

    class Meta:
        model = Course
        fields = ['id', 'name', 'category', 'summary', 'cover',
                  'age_label', 'lessons', 'duration_label', 'price_label',
                  'status']
        read_only_fields = fields

    def get_cover(self, obj):
        if not obj.cover:
            # 空串而不是 None：前端 WXML 用 {{item.cover}} 判真假，
            # null 和 '' 在模板里都为假，但返回 None 会让 JSON 里出现 null，
            # 前端写 ``if (course.cover === '')`` 这种判断就会失效。
            return ''
        try:
            return self.context['request'].build_absolute_uri(obj.cover.url)
        except (KeyError, ValueError):
            # 没有 request 上下文（单元测试直连序列化器）或文件已丢失
            return ''

    def get_age_label(self, obj):
        """拼「6-9岁」/「6岁以上」/ 空串

        三种情况分开处理，而不是简单 f'{min}-{max}'：
        只填下限（``age_min=6, age_max=None``）在某些课程里是真实存在的
        ——「8岁以上、上不封顶」的进阶课就是这种。硬拼会得到「8-None岁」。
        """
        lo, hi = obj.age_min, obj.age_max
        if lo and hi:
            return f'{lo}-{hi}岁'
        if lo:
            return f'{lo}岁以上'
        if hi:
            return f'{hi}岁以下'
        return ''

    def get_duration_label(self, obj):
        """120 →「2小时」，90 →「1.5小时」，45 →「45分钟」

        为什么不统一成分钟：家长问「一次上多久」时，脑子里的单位是小时。
        「每次 120 分钟」要在心里做一次除法，「每次 2 小时」不用。
        整小时之外的零头保留分钟，避免把 90 分钟说成「1.5 小时」这种
        还要再算一次的说法。
        """
        m = obj.duration_min
        if not m:
            return ''
        if m < 60:
            return f'{m}分钟'
        if m % 60 == 0:
            return f'{m // 60}小时'
        return f'{m // 60}小时{m % 60}分钟'

    def get_price_label(self, obj):
        """价格留空就返回空串，前端整块不渲染

        按产品口径「价格可选、默认不显示」。这里不做「面议」之类的兜底文案：
        运营没填就是不希望展示价格，前端替他写一句「面议」等于替他做了决定。
        真要写「面议」，运营把 ``price`` 空着、在 ``summary`` 里说就行。
        """
        if obj.price is None:
            return ''
        # Decimal('1980.00') → '1980'；有零头才保留两位
        value = obj.price
        if value == value.to_integral_value():
            return f'¥{int(value)}'
        return f'¥{value:.2f}'


class CourseDetailSerializer(CourseListSerializer):
    """课程详情：列表字段 + 介绍 + 大纲

    继承列表序列化器而不是重写一遍：两个接口的卡片头字段必须一致，
    否则从列表点进详情时，课程名或价格的显示格式会变一下 ——
    这种不一致用户说不清哪里怪，但会明显感到「点了以后像换了个东西」。
    """

    chapters = CourseChapterSerializer(many=True, read_only=True)
    status_label = serializers.CharField(source='get_status_display',
                                         read_only=True)

    class Meta(CourseListSerializer.Meta):
        fields = CourseListSerializer.Meta.fields + [
            'intro', 'age_min', 'age_max', 'duration_min', 'chapters',
            'status_label',
        ]
        read_only_fields = fields
