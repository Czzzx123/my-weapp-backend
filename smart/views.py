import base64
import logging
import time
from datetime import datetime

import requests
from django.db.models import Q, Sum
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.mixins import ListModelMixin, RetrieveModelMixin
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet
from rest_framework_simplejwt.tokens import RefreshToken

from libs.wechat import WeChatConfigError, WeChatError, code2session

from . import avatar_service, login_service, sms
from .models import (
    Banner,
    ClassSession,
    Course,
    Enrollment,
    HourLog,
    LearningPost,
    Notice,
    ParentStudent,
    Student,
)
from .serializer import (
    BannerSerializer,
    BindMobileSerializer,
    CourseDetailSerializer,
    CourseListSerializer,
    HourItemSerializer,
    LearningPostSerializer,
    LessonRecordSerializer,
    LoginSerializer,
    NoticeDetailSerializer,
    NoticeListSerializer,
    ScheduleItemSerializer,
    SendSmsSerializer,
    UpdateProfileSerializer,
)

logger = logging.getLogger(__name__)

# 业务成功码，与前端 request.js 的约定一致
OK = 100


def ok(**payload) -> Response:
    """统一的成功响应。额外字段直接平铺进顶层，与既有 banner/notice 接口保持一致。"""
    return Response({'code': OK, 'msg': '成功', **payload})


def fail(msg: str, code: int = 400) -> Response:
    """统一的失败响应。

    code 沿用 HTTP 语义便于前端 request.js 统一处理：
    401 会让前端清理 token 并跳回登录页。
    """
    return Response({'code': code, 'msg': msg})


# ============================================================
# 基础内容（匿名可访问）
# ============================================================


def notice_queryset():
    """对外的公告查询集 —— 列表与首页都走这里

    三个条件缺一不可：

    1. ``is_delete=False`` —— 软删除的不出。
    2. ``status='online'`` —— 草稿和已下线都不进列表。
    3. ``publish_time__lte=now`` —— **未来时间等于预约发布**，
       到点前不该出现。这一条让运营填个未来时间就能定时发，
       不需要任何定时任务去「到点改状态」。
    """
    return (Notice.objects
            .filter(is_delete=False, status='online',
                    publish_time__lte=timezone.now())
            .order_by('-publish_time', '-id'))


class BannerView(GenericViewSet, ListModelMixin):
    """首页轮播图（附带最新一条公告）"""

    queryset = Banner.objects.all().filter(is_delete=False).order_by('order')[:3]
    serializer_class = BannerSerializer

    def list(self, request, *args, **kwargs):
        res = super().list(request, *args, **kwargs)
        # 首页展示「最新公告」，必须倒序；此前为升序，永远返回最早一条。
        #
        # **过滤口径必须和 NoticeView 的列表完全一致**，否则会出现
        # 「列表页里看不到，但首页顶上挂着」这种自相矛盾的情况 ——
        # 运营把一条公告设成草稿或下线，首页照样显示，他还以为自己没保存成功。
        notice = notice_queryset().first()
        # 无公告时必须返回 null，不能把 None 喂给 serializer
        # （那样会得到 {"title":"","img":null,"content":""} 的空壳对象，
        #   下游用 typeof/!==null 判断会误认为"有公告"）
        notice_data = (NoticeListSerializer(notice, context={'request': request}).data
                       if notice else None)
        return Response({'code': 100, 'msg': '成功', 'banner': res.data, 'notice': notice_data})


class NoticeView(GenericViewSet, ListModelMixin, RetrieveModelMixin):
    """公告列表 + 详情

    **匿名可读**，与 ``/smart/courses/``、``/smart/learning/`` 同口径 ——
    公告是公开宣传内容，没有登录的家长和来访咨询者都应该能看。

    **列表与详情的过滤口径故意不同**（和 Course 完全一致）：

    - 列表只出 ``online`` 且已到发布时间。
    - 详情放行 ``online`` + ``offline``，``draft`` 与「未到发布时间」一律 404。

    为什么详情放行 ``offline``：家长可能把公告转发到家长群，机构下线后
    那条链接还在。如果详情也 404，家长点进去看到「公告不存在」，
    第一反应是「链接坏了」而不是「这条已经过期了」。

    为什么 ``draft`` 是 404 而不是 403：草稿意味着运营正在写，
    可能只有半句话。这时候连「这里有份草稿」这个事实都不该暴露。

    为什么「未到发布时间」也 404：预约发布如果不拦详情，就只做到了
    「不在列表里出现」，内容照样能被猜到 id 的人看到 ——
    运营设了明天发，今天就有人看过了。想提前看内容，后台编辑页里就能看。
    """

    queryset = Notice.objects.all()
    serializer_class = NoticeListSerializer
    pagination_class = None

    def get_queryset(self):
        if self.action == 'retrieve':
            # 详情放行 offline，但仍排除软删除、草稿，**以及还没到发布时间的**。
            #
            # 未来时间那条也要排除：不然「预约发布」就只做到了「不在列表里出现」，
            # 内容本身照样能被猜到 id 的人打开 —— 运营设了明天发，今天就有人看过了，
            # 这违背他对「预约」的理解。想提前看内容，后台编辑页里就能看。
            return (Notice.objects
                    .filter(is_delete=False, publish_time__lte=timezone.now())
                    .exclude(status='draft'))
        return notice_queryset()

    def get_serializer_class(self):
        if self.action == 'retrieve':
            return NoticeDetailSerializer
        return NoticeListSerializer

    def list(self, request, *args, **kwargs):
        serializer = self.get_serializer(self.get_queryset(), many=True)
        # 键名用 notices，与 BannerView 的 banner、CourseView 的 courses 同习惯
        return ok(notices=serializer.data)

    def retrieve(self, request, *args, **kwargs):
        # 不用 ``self.get_object()``：它在找不到时抛的 Http404 文案是
        # 「No Notice matches the given query.」—— 英文、且提到了模型名，
        # 会被 exceptions.custom_exception_handler 原样塞进 msg 返回。
        #
        # 「草稿」和「不存在」返回同一句话：草稿不该让任何人知道它存在。
        instance = self.get_queryset().filter(pk=kwargs.get('pk')).first()
        if instance is None:
            return Response({'code': 404, 'msg': '公告不存在或已下线'},
                            status=status.HTTP_404_NOT_FOUND)
        serializer = self.get_serializer(instance)
        return ok(notice=serializer.data)


class LearningPostView(GenericViewSet, ListModelMixin):
    """首页「上课日常」列表 —— 课程 / 活动的展示。

    **匿名可访问，这是刻意的。**
    这里的图片是课程活动的公开宣传照（家长、来访咨询的人都能看），
    不是孩子的隐私照片。真正需要按班级 / 学生隔离的是「电子相册」，
    那是另一个未开发的功能，届时才需要做媒体鉴权。

    ``is_delete=False`` 在这里过滤，而不是靠 queryset 的默认 manager：
    后台是软删除（``is_delete`` 打勾），硬删会让已发出的分享链接 404。

    **分页用游标（``?before=<cursor>``）而不是页码。**
    2026-11-27 之前这里写死 ``[:3]``，前端也只有「查看全部」一个死链，
    后来产品口径改成「首页一直往下滑就是全部」。
    选游标不选 ``?page=2`` 的原因：家长正划着的时候运营发了一条新动态，
    页码分页会让整体偏移一格 —— 第 1 页最后一条在第 2 页又来一遍，
    或者客户端正加载着的那条被挤掉。游标锚在**「发布时间 + id」上**，
    插入新记录不影响已经翻过的位置，翻页期间绝不会重复也不会漏。

    ``has_more`` 用「多取一条」判断，不用 ``COUNT(*)``：
    这张表会一直增长，每次翻页都全表 count 是白花的开销。

    **排序必须是 ``-create_time, -id``，不能是 ``-id``。**
    这个坑 2026-11-27 踩过一次：当时为了「游标严密」把排序改成 ``-id``，
    结果运营补录一条去年的活动，它 id 最大、create_time 最旧，
    直接窜到列表最顶端 —— 家长看到的最新动态其实是一年前的。
    id 是**录入顺序**，create_time 才是**发布时间**，两者不是一回事。
    ``-id`` 只用来打破 create_time 并列（同一批导入的数据常撞在一起）。
    """

    queryset = LearningPost.objects.filter(is_delete=False)
    serializer_class = LearningPostSerializer
    # 不用 DRF 的分页器：它会改写响应体成 {count, next, results}，
    # 这个接口的契约是平铺的 {code, msg, daily}，改了前端就要跟着改。
    pagination_class = None

    # 一页 6 条。为什么不是 3：一屏大约看得到 2~3 张卡，
    # 6 条能保证「滑到底部时下一批已经在路上」，不会一顿一顿地等。
    DEFAULT_PAGE_SIZE = 6
    # 上限 20，防止有人手写 ?page_size=9999 拖垮数据库
    MAX_PAGE_SIZE = 20

    # 游标内部的字段分隔符。用 '|' 是因为它不会出现在 isoformat 里。
    _CURSOR_SEP = '|'

    def list(self, request, *args, **kwargs):
        qs = self.filter_queryset(self.get_queryset())

        # ---- 游标过滤 ----
        # 游标编码了「上一条的 create_time + id」两项。只带 id 是不够的：
        # 排序按 create_time，若只按 id 过滤，遇到「id 大但时间早」的记录
        # 会直接跳过一大片（或反过来重复）。
        before = request.query_params.get('before')
        if before:
            decoded = self._decode_cursor(before)
            if decoded:
                ts, pk = decoded
                # 严格小于 (ts, pk) 的记录。
                # 拆成两段 OR 而不是简单 `create_time__lte=ts`：
                # 后者会把同一时刻的其余记录重复发一遍（它们不比 ts 更小）。
                qs = qs.filter(
                    Q(create_time__lt=ts) | Q(create_time=ts, id__lt=pk))
            elif before.isdigit() and int(before) > 0:
                # 兼容裸数字游标（早期调试留的）。
                # 生产前端一律透传 next_cursor，不会走到这里；
                # 留着是为了能直接 curl 手敲一个数字验证。
                qs = qs.filter(id__lt=min(int(before), 2 ** 63 - 1))
            # 其余情况（乱码、负数、空串）当「没有游标」处理 → 第一页。
            # 首页为了一个可选参数整屏报错不值得。

        page_size = self._page_size(request)
        rows = list(qs.order_by('-create_time', '-id')[:page_size + 1])
        has_more = len(rows) > page_size
        rows = rows[:page_size]

        serializer = self.get_serializer(rows, many=True)
        return ok(
            daily=serializer.data,
            has_more=has_more,
            # 下一页的请求参数，前端**原样透传**回 `?before=` 即可，
            # 不要去解析它 —— 内部结构随时可能变。
            next_cursor=self._encode_cursor(rows[-1]) if (has_more and rows) else None,
        )

    def _encode_cursor(self, obj) -> str:
        """把「发布时间 + id」编成一个不透明字符串。

        为什么不直接把两个值拼在 query 里（``?t=..&id=..``）：
        前端拼字符串的地方越多，漏 encode 的机会越大（isoformat 里有
        ``+`` 和 ``:``，进 URL 会被解释成空格或截断）。
        base64url 只有 ``A-Za-z0-9-_``，可以直接拼，不需要 encodeURIComponent。
        """
        raw = f'{obj.create_time.isoformat()}{self._CURSOR_SEP}{obj.id}'
        return base64.urlsafe_b64encode(raw.encode()).decode().rstrip('=')

    def _decode_cursor(self, raw: str):
        """解析游标，返回 ``(datetime, id)``；任何异常都返回 ``None``。

        不抛异常是刻意的：游标来自 URL，用户完全可能手改或复制残缺。
        解析失败就当「没传游标」退回第一页，比 500 友好。
        """
        if not raw or len(raw) > 200:
            # 长度上限防一个超长字符串把 base64 解码拖住
            return None
        try:
            # 编码时去掉了 '=' padding，解码要补回来
            padded = raw + '=' * (-len(raw) % 4)
            decoded = base64.urlsafe_b64decode(padded).decode()
            ts_raw, pk_raw = decoded.split(self._CURSOR_SEP)
            return datetime.fromisoformat(ts_raw), int(pk_raw)
        except (ValueError, TypeError, UnicodeDecodeError):
            return None

    def _page_size(self, request) -> int:
        """读 ``?page_size=``，夹在 [1, MAX_PAGE_SIZE] 之间。

        解析失败一律退回默认值而不是报 400：这是首页，为了一个可选参数
        整页白屏不值得。
        """
        raw = request.query_params.get('page_size')
        try:
            size = int(raw)
        except (TypeError, ValueError):
            return self.DEFAULT_PAGE_SIZE
        return max(1, min(size, self.MAX_PAGE_SIZE))

    def _page_size(self, request) -> int:
        """读 ``?page_size=``，夹在 [1, MAX_PAGE_SIZE] 之间。

        解析失败一律退回默认值而不是报 400：这是首页，为了一个可选参数
        整页白屏不值得。
        """
        raw = request.query_params.get('page_size')
        try:
            size = int(raw)
        except (TypeError, ValueError):
            return self.DEFAULT_PAGE_SIZE
        return max(1, min(size, self.MAX_PAGE_SIZE))


# ============================================================
# 课程展示（匿名可读）
# ============================================================


class CourseView(GenericViewSet, ListModelMixin, RetrieveModelMixin):
    """小程序「课程」页：列表 + 详情

    **匿名可读，与 ``/smart/learning/`` 口径一致。**
    这是公开招生内容 —— 家长、来访咨询的人都能看，不需要登录。

    列表和详情的过滤口径**故意不同**，这是本视图最容易写错的地方：

    - 列表只出 ``status='online'``。草稿和已下架都不该出现在货架上。
    - 详情放行 ``online`` + ``offline``，但 ``draft`` 一律 404。

    为什么详情要放行 ``offline``：家长可能把课程页转发到群里、收藏过，
    机构下架后那些链接还在。如果详情也一并 404，家长点进去看到
    「课程不存在」，第一反应是「链接坏了/我被骗了」，而不是「这门课不开了」。
    正确做法是让他看到内容，并在顶部标一句「该课程已下架」——
    前端读 ``status`` 自己决定要不要显示这条提示。

    为什么 ``draft`` 要 404 而不是也放行：草稿意味着运营正在写，
    可能文案只写了半句。这时的内容不该被任何人看到，
    连「我有个草稿」这个事实都不该暴露（所以是 404 不是 403）。

    **不用 DRF 的 pagination。** 课程是有限的（十几门量级），
    一页给完比让前端翻页更简单；真多到需要分页时再加
    ``page_size`` 参数也不会破坏现有契约。
    """

    queryset = Course.objects.all()
    serializer_class = CourseListSerializer
    pagination_class = None

    def get_queryset(self):
        # 详情要预取大纲，否则详情页会为 chapters 多发一次查询
        # （只有一条记录，影响很小，但预取是零成本的）
        if self.action == 'retrieve':
            return (Course.objects
                    .exclude(status='draft')
                    .prefetch_related('chapters'))
        return Course.objects.filter(status='online').order_by('id')

    def get_serializer_class(self):
        if self.action == 'retrieve':
            return CourseDetailSerializer
        return CourseListSerializer

    def list(self, request, *args, **kwargs):
        serializer = self.get_serializer(self.get_queryset(), many=True)
        # 键名用 courses，与 BannerView 的 banner、LearningPostView 的 daily
        # 保持同一种「内容名 = 复数键」的习惯
        return ok(courses=serializer.data)

    def retrieve(self, request, *args, **kwargs):
        # 不用 ``self.get_object()``：它在找不到时抛的 Http404 文案是
        # 「No Course matches the given query.」—— 英文、且提到了模型名。
        # 这句话会被 exceptions.custom_exception_handler 原样塞进 msg 返回，
        # 家长在详情页看到的就是这句。自己接管，换成能显示的中文。
        #
        # 为什么把「草稿」和「不存在」说成同一句：草稿课程不该让任何人
        # 知道它存在。分开说（「该课程还在编辑中」）等于告诉外人
        # 「这里有个草稿，改天再来」。
        instance = self.get_queryset().filter(pk=kwargs.get('pk')).first()
        if instance is None:
            return Response(
                {'code': 404, 'msg': '课程不存在或已下架'},
                status=status.HTTP_404_NOT_FOUND)
        serializer = self.get_serializer(instance)
        return ok(course=serializer.data)


# ============================================================
# 登录（双入口）
# ============================================================


@api_view(['POST'])
@permission_classes([AllowAny])
def send_sms(request):
    """发送短信验证码。

    开发期（SMS_DEV_FIXED_CODE=True）固定返回 8888，不真的发短信。
    """
    serializer = SendSmsSerializer(data=request.data)
    if not serializer.is_valid():
        return fail(_first_error(serializer.errors))

    mobile = serializer.validated_data['mobile']
    sent, reason = sms.send_code(mobile)
    if not sent:
        return fail(reason)

    return ok(message='验证码已发送')


@api_view(['POST'])
@permission_classes([AllowAny])
def login(request):
    """双入口登录。

    - 手机号登录：``{mobile, code}``
    - 微信静默登录：``{wx_code}``

    成功后统一签发 JWT 并返回家长信息与已绑孩子。
    """
    serializer = LoginSerializer(data=request.data)
    if not serializer.is_valid():
        return fail(_first_error(serializer.errors))

    data = serializer.validated_data

    if data['mode'] == 'mobile':
        # ---- 手机号 + 验证码 ----
        mobile = data['mobile']
        passed, reason = sms.verify_code(mobile, data['code'])
        if not passed:
            return fail(reason)

        # resolve_identity 会在「该手机号已有另一条微信账号」时自动合并，
        # 返回的才是存活账号，必须用它签 JWT
        parent = login_service.resolve_identity(mobile=mobile)
        login_service.match_children(parent)

    else:
        # ---- 微信静默登录 ----
        try:
            session = code2session(data['wx_code'])
        except WeChatConfigError:
            # 配置问题不该让用户看到细节（AppID / AppSecret 没配或配错）
            logger.error('code2session 配置错误，请检查 .env 的 WECHAT_APPID / WECHAT_APPSECRET')
            return fail('服务暂时不可用，请稍后再试', code=500)
        except WeChatError as exc:
            # 业务失败：code 无效、已用过、频率超限等。
            # errcode 要记下来，否则排查时只能看到「登录凭证已失效」这种笼统提示，
            # 分不清到底是 40029（过期）还是 40163（重复使用）。
            logger.warning('code2session 业务失败 errcode=%s errmsg=%s', exc.errcode, exc.errmsg)
            return fail(exc.message)
        except requests.RequestException as exc:
            # 只捕获网络层故障。原来这里写的是 except Exception，
            # 会把 KeyError / AttributeError 这类编程错误一起吞成「网络不稳定」，
            # 真正的 bug 被藏起来，日志里也看不到。现在只挡 requests 的异常。
            logger.warning('code2session 网络故障：%s', exc)
            return fail('网络不太稳定，请重试')
        # 其余异常（KeyError、编程错误）不在这里捕获 ——
        # 让它们冒泡成 500 并被 EXCEPTION_HANDLER 记录，
        # 否则线上出了 bug 却表现为「网络不好」，永远查不到。

        parent = login_service.resolve_identity(openid=session['openid'])
        login_service.match_children(parent)

    refresh = RefreshToken.for_user(parent)
    payload = login_service.build_login_payload(parent, request=request)

    return ok(token=str(refresh.access_token), **payload)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def profile(request):
    """返回当前登录家长的完整信息与孩子列表。"""
    parent = request.user
    payload = login_service.build_login_payload(parent, request=request)
    return ok(**payload)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def bind_mobile(request):
    """微信登录的用户补手机号，补完立即匹配孩子。

    补号后孩子列表可能从空变成非空，所以直接把新的 payload 返回，
    前端不用再发一次 profile 请求。

    **补号可能触发账号合并**：如果该手机号已属于另一条账号（用户以前用
    验证码登录过），两条会合并成一条，当前 JWT 里的 user_id 就失效了。
    因此这里必须**重新签发 token** 一并返回，前端要更新本地 token，
    否则下一次请求就会 401。
    """
    serializer = BindMobileSerializer(data=request.data)
    if not serializer.is_valid():
        return fail(_first_error(serializer.errors))

    survivor = login_service.bind_mobile(request.user, serializer.validated_data['mobile'])

    # 用存活账号重签 token（可能与原 token 指向同一个 id，也可能换了）
    refresh = RefreshToken.for_user(survivor)
    payload = login_service.build_login_payload(survivor, request=request)

    return ok(token=str(refresh.access_token), **payload)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def logout(request):
    """退出登录。

    JWT 是无状态的，服务端没有 session 可清，实际动作在前端：
    删掉本地 token 即可。这里只做语义占位，方便前端统一调用。
    """
    return ok(message='已退出')


# ============================================================
# 教务：课表 / 课时（家长端只读）
# ============================================================


def _my_student_ids(parent) -> list:
    """当前家长名下**在读**的孩子 id 列表。

    这里是所有家长端教务接口的唯一入口，必须统一走它：
    漏掉 ``status='active'`` 会把已退班的孩子也带出来；
    漏掉家长维度过滤就是越权（家长 A 能看到家长 B 的孩子课表）。
    """
    return list(
        ParentStudent.objects.filter(
            parent=parent, student__status='active',
        ).values_list('student_id', flat=True)
    )


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def schedule(request):
    """我的课表 —— 每周固定安排。

    **只返回「每周固定」的常规课表，不含临时调课 / 单次停课。**
    ``ClassSession.status='suspended'`` 表示这个时段长期停掉，
    这类记录照样返回，但带 ``status`` 字段让前端标灰显示，
    而不是直接过滤掉 —— 直接不返回会让家长以为「孩子这周没课」，
    实际是「课停了但没人通知」，两种情况必须让家长看得出来。

    匿名不可访问：课表含孩子姓名与班级，属隐私数据。
    """
    student_ids = _my_student_ids(request.user)
    if not student_ids:
        # 没绑孩子 / 孩子都已退班：返回空数组，不要报错。
        # 前端据此显示「还没有课表」，报错会让家长以为系统坏了。
        return ok(schedule=[])

    qs = (
        ClassSession.objects
        .filter(
            course_class__enrollments__student_id__in=student_ids,
            # 已结班的班级不该再出现在课表上，否则家长会去上课
            course_class__status='active',
            course_class__enrollments__status='active',
        )
        # 一个班有多个时段时，同一学生会被 join 出多条 —— 这正是我们要的
        .select_related('course_class', 'course_class__course')
        .distinct()
        .order_by('weekday', 'start_time')
    )

    # 上面只拿到时段，拿不到「是哪个孩子的」。所以按学生逐个查，
    # 而不是一次查完再拼 —— 孩子数量在个位数，多几次查询代价很小，
    # 换来的是代码一眼能看懂（谁的孩子对应哪些时段清清楚楚）。
    items = []
    for sid in student_ids:
        student = Student.objects.filter(id=sid).first()
        if not student:
            continue
        enrolled_class_ids = Enrollment.objects.filter(
            student_id=sid, status='active',
            course_class__status='active',
        ).values_list('course_class_id', flat=True)

        if not enrolled_class_ids:
            continue

        for s in ClassSession.objects.filter(
            course_class_id__in=list(enrolled_class_ids)
        ).select_related('course_class', 'course_class__course').order_by(
            'weekday', 'start_time'
        ):
            items.append({
                'student': {'id': student.id, 'name': student.name},
                'course_class': {
                    'id': s.course_class_id,
                    'name': s.course_class.name,
                    'course': {'name': s.course_class.course.name},
                    'teacher': s.course_class.teacher,
                    'room': s.course_class.room,
                },
                'id': s.id,
                'weekday': s.weekday,
                'get_weekday_display': s.get_weekday_display(),
                'start_time': s.start_time,
                'end_time': s.end_time,
                'status': s.status,
                'get_status_display': s.get_status_display(),
                'substitute_teacher': s.substitute_teacher,
            })

    # 孩子间顺序按 id，同一孩子内按周几 + 时间
    serializer = ScheduleItemSerializer(items, many=True)
    return ok(schedule=serializer.data)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def hours(request):
    """我的课时 —— 每个孩子每个班的额度与剩余。

    ``remain`` 实时由 ``HourLog`` 流水汇总得出，不读任何冗余列。
    已结课 / 已退费的报名照样返回，前端按 ``status`` 分组显示，
    直接过滤掉家长就查不到历史账了。
    """
    student_ids = _my_student_ids(request.user)
    if not student_ids:
        return ok(hours=[])

    qs = (
        Enrollment.objects
        .filter(student_id__in=student_ids)
        .select_related('student', 'course_class', 'course_class__course')
        # 一次 annotate 把所有流水的和算出来，避免每个报名再单独聚合一次
        .annotate(_sum_delta=Sum('hour_logs__delta'))
        .order_by('student_id', '-enroll_time')
    )

    serializer = HourItemSerializer(qs, many=True)
    return ok(hours=serializer.data)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def lesson_records(request):
    """上课记录 —— 孩子哪天上了哪节课、扣了几课时。

    **只返回消课记录（reason='consumed'），不含充值/冲正/手工调整。**
    家长打开这一页想看的是「孩子上过哪些课」，不是「账怎么平的」。
    充值记录在课时页的「共 N / 已用 M」里已经体现，重复展示只会让人算不清。

    撤销过的记录照样返回，带 ``is_revoked``。若直接过滤掉，
    家长之前看到的「11月25日 扣 1 课时」会凭空消失，他会以为系统偷偷改账。

    支持 ``?student_id=`` 只看某一个孩子；不传则返回名下全部在读孩子。
    """
    student_ids = _my_student_ids(request.user)
    if not student_ids:
        return ok(records=[])

    # 前端传的 student_id 必须在自己的范围内。不校验就是越权：
    # 改个数字就能看到别人家孩子的上课记录。
    raw_sid = request.GET.get('student_id', '')
    if raw_sid:
        if not raw_sid.isdigit() or int(raw_sid) not in student_ids:
            return fail('无权查看该学生的记录', code=403)
        student_ids = [int(raw_sid)]

    qs = (
        HourLog.objects
        .filter(
            enrollment__student_id__in=student_ids,
            reason='consumed',
        )
        .select_related(
            'enrollment__student',
            'enrollment__course_class__course',
            'session',
        )
        # 按上课日期倒序，同一天按签到时间倒序 ——
        # 家长最关心最近上的课，而不是最近被操作的课（补签会打乱后者）
        .order_by('-lesson_date', '-create_time')
    )

    serializer = LessonRecordSerializer(qs, many=True)
    return ok(records=serializer.data)


@api_view(['GET'])
@permission_classes([AllowAny])
def notify_config(request):
    """订阅消息的前端配置 —— 模板 id 从后端下发，不写死在小程序里。

    为什么不让前端硬编码 tmplId：
    模板 id 属于「微信后台配置」，跟运营动作绑定，不跟代码版本绑定。
    写死在前端的话，每次换模板（改文案、字段对不齐）都要走一遍
    小程序发版审核，而审核通常要好几天。下发就只是改个环境变量。

    匿名可访问：家长还没登录时也可能想先授权（登录页引导），
    这时没有 token。模板 id 本身不是敏感信息。

    返回 ``template_id`` 为空字符串表示「后台还没配模板」，
    前端据此隐藏授权按钮，而不是点了才发现失败。

    为什么要一次下发两个模板
    ------------------------
    微信的 ``requestSubscribeMessage`` 一次可以传多个 tmplIds，
    家长在一个弹窗里勾选，**每个模板各自获得一条额度**。
    分成两次弹窗会让家长连点两遍，第二遍的拒绝率明显更高。
    所以这里把「签到通知」和「上课前提醒」一起给前端，
    让它们合并成一次授权。
    """
    from django.conf import settings

    checkin = (getattr(settings, 'WECHAT_TEMPLATE_CHECKIN', '') or '').strip()
    before_class = (getattr(settings, 'WECHAT_TEMPLATE_BEFORE_CLASS', '') or '').strip()

    # 只把配好的塞进去：没配的模板 id 传给微信会报 20001（模板不存在），
    # 整个授权弹窗都会失败 —— 连带把另一个本来能用的模板也搞挂。
    tmpl_ids = [t for t in (checkin, before_class) if t]

    return ok(
        # 上课签到提醒（签到成功后发给家长）。保留这个字段是为了兼容
        # 已经发出去的旧版小程序 —— 它只认 template_id。
        template_id=checkin,
        # 上课前提醒（开课前 N 小时发给家长）
        template_id_before_class=before_class,
        # 一次性授权用的完整列表，前端直接传给 tmplIds
        tmpl_ids=tmpl_ids,
        # 是否可用。一个模板都没配时前端不显示「开启提醒」按钮
        enabled=bool(tmpl_ids),
    )


# ============================================================
# 请假（家长端，必须登录）
#
# 口径见 smart/leave.py 的模块注释：提交即生效、开课后不能请、不扣课时。
# 三个接口都走 _my_student_ids 那一套越权防线 —— 请假是**写**操作，
# 越权后果比查询更严重（能给别人的孩子请假，老师名单就乱了）。
# ============================================================


def _parse_date(raw: str):
    """解析 ``YYYY-MM-DD``。返回 ``None`` 表示格式不对。

    为什么不用 DRF 的 DateField：这里的三个接口都只有一两个参数，
    为了一个日期字段引入一整个 Serializer 反而更难读。手写解析时
    **必须**把异常接住 —— ``datetime.date.fromisoformat('')`` 会抛
    ValueError，直接冒到 500，前端只会看到「服务异常」。
    """
    import datetime

    try:
        return datetime.date.fromisoformat((raw or '').strip())
    except (ValueError, TypeError):
        return None


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def leave_submit(request):
    """提交请假。

    参数：
        student_id   孩子 id（必填）
        session_id   上课时段 id（必填）
        lesson_date  ``YYYY-MM-DD``（必填）
        reason       原因（可选，最多 128 字）

    为什么 ``lesson_date`` 必填而不能由后端按 session 推：
    同一个「周三 16:00」既可能是这周三也可能是下周三，
    后端推出来的大概率是「下一个周三」，而家长想请的很可能是今天。
    推错一天，老师名单就和实际对不上 —— 这种错还没人看得出来。
    """
    from . import leave as leave_service

    student_id = request.POST.get('student_id') or request.data.get('student_id')
    session_id = request.POST.get('session_id') or request.data.get('session_id')
    raw_date = request.POST.get('lesson_date') or request.data.get('lesson_date')
    reason = request.POST.get('reason') or request.data.get('reason') or ''

    try:
        student_id = int(student_id)
        session_id = int(session_id)
    except (TypeError, ValueError):
        return fail('参数不完整，请重新进入页面')

    lesson_date = _parse_date(raw_date)
    if not lesson_date:
        return fail('请假日期格式不对')

    try:
        obj = leave_service.submit(
            request.user, student_id, session_id, lesson_date, reason)
    except leave_service.LeaveError as exc:
        return fail(exc.message)

    return ok(leave=_serialize_leave(obj), msg='已提交请假')


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def leave_cancel(request):
    """撤销请假。撤销后这节课的上课提醒会恢复。

    参数：``leave_id``
    """
    from . import leave as leave_service

    try:
        leave_id = int(request.POST.get('leave_id') or request.data.get('leave_id'))
    except (TypeError, ValueError):
        return fail('参数不完整，请刷新页面重试')

    try:
        obj = leave_service.cancel(request.user, leave_id)
    except leave_service.LeaveError as exc:
        return fail(exc.message)

    return ok(leave=_serialize_leave(obj), msg='已撤销请假')


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def leave_list(request):
    """我的请假记录 —— 包括已撤销的。

    包括已撤销是有意的：家长点进去要能看到「我上周撤过一次」，
    否则会反复怀疑自己到底提交成功没有。
    """
    from . import leave as leave_service

    items = leave_service.my_leaves(request.user)
    return ok(leaves=[_serialize_leave(x) for x in items])


def _serialize_leave(obj) -> dict:
    """请假记录的对外形态。

    字段名刻意用 ``date`` 而不是模型的 ``lesson_date``：
    前端契约里「日期」一律叫 ``date``（与课表页一致），
    在这里改名比在前端每个页面各适配一次划算。
    """
    session = obj.session
    return {
        'id': obj.id,
        'student': {'id': obj.student_id, 'name': obj.student.name},
        'course_class': {
            'id': session.course_class_id,
            'name': session.course_class.name,
            'teacher': session.course_class.teacher,
            'room': session.course_class.room,
        },
        'session_id': obj.session_id,
        'weekday': session.weekday,
        'get_weekday_display': session.get_weekday_display(),
        'start_time': session.start_time,
        'end_time': session.end_time,
        'date': obj.lesson_date,
        'reason': obj.reason,
        'status': obj.status,
        'get_status_display': obj.get_status_display(),
        'create_time': obj.create_time,
        'cancel_time': obj.cancel_time,
    }


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def update_profile(request):
    """修改昵称 / 头像。两个字段都可选，支持只传一个。

    为什么必须是 multipart：
    头像走 ``wx.uploadFile`` 传二进制，不用 base64 —— base64 会让体积膨胀
    约 33%，2MB 的图会变成 2.7MB，很容易撞到小程序的请求体上限。

    **头像的坑（务必记住）**：
    微信 ``chooseAvatar`` 返回的是 ``http://tmp/xxx`` 这样的**临时路径**，
    小程序重启后失效。绝不能把它当 URL 存进数据库，必须先上传到我们自己的
    服务器。这也是为什么这里要接收文件而不是接收一个 URL 字符串。
    """
    # 先按 Content-Length 挡一道。
    # 必须放在 serializer 之前：DRF 的 ImageField 校验要把整个文件读进内存
    # 才能判断是不是图片，一个 200MB 的上传会在这一步直接吃掉内存。
    # multipart 有边界和头部的额外开销，留 512KB 余量。
    if _declared_content_length(request) > avatar_service.MAX_UPLOAD_BYTES + 512 * 1024:
        return fail('图片太大了，请选 2MB 以内的')

    serializer = UpdateProfileSerializer(data=request.data)
    if not serializer.is_valid():
        return fail(_first_error(serializer.errors))

    parent = request.user
    data = serializer.validated_data
    changed = []

    # ---- 昵称 ----
    if 'nickname' in data:
        parent.nickname = data['nickname']
        changed.append('nickname')

    # ---- 头像 ----
    if 'avatar' in data:
        try:
            content = avatar_service.process_avatar(data['avatar'])
        except avatar_service.AvatarError as exc:
            return fail(str(exc))

        # 先**把旧文件路径存成字符串**，不能存 FieldFile 对象。
        # 这是个很隐蔽的坑：FieldFile 内部共享 name 属性，
        # 执行 parent.avatar.save(...) 之后 old_avatar.name 也会变成新文件名，
        # 于是「删旧文件」实际删的是刚存好的新文件 —— 头像传上去立刻消失。
        old_avatar_path = parent.avatar.path if parent.avatar else ''

        # 文件名用 parent.id + 时间戳。时间戳是为了绕过图片缓存：
        # 同名 URL 会让小程序继续显示旧图，用户以为没生效。
        filename = f'parent_{parent.id}_{int(time.time())}.webp'
        parent.avatar.save(filename, content, save=False)
        changed.append('avatar')

        parent.save(update_fields=changed)
        avatar_service.delete_avatar_file_by_path(old_avatar_path)
    else:
        if changed:
            parent.save(update_fields=changed)

    logger.info('家长 %s 修改资料：%s', parent.id, changed or '无')

    # 返回完整的 payload，前端直接用它刷新本地缓存，不用再发一次 profile
    payload = login_service.build_login_payload(parent, request=request)
    return ok(**payload)


def _declared_content_length(request) -> int:
    """读取请求体声明的字节数，拿不到或非法时返回 0。

    ``CONTENT_LENGTH`` 是**客户端可控的头**，直接 ``int()`` 会被玩：
    传个 ``abc`` 就是 ValueError → 500。所以这里要兜住。

    返回 0 的含义是「不知道」，不是「空请求」—— chunked 上传
    （``Transfer-Encoding: chunked``）根本不带这个头，取到的是空字符串。
    此时前置检查失效属于预期行为，大小限制交给 serializer 的
    ``ImageField`` 和 ``avatar_service`` 兜底（那两处都在）。
    """
    raw_length = request.META.get('CONTENT_LENGTH')
    if not raw_length:
        return 0
    try:
        return int(raw_length)
    except (TypeError, ValueError):
        logger.warning('CONTENT_LENGTH 不是合法数字：%r，跳过前置大小检查', raw_length)
        return 0


def _first_error(errors: dict) -> str:
    """从 DRF 的嵌套错误结构里取第一条中文提示。"""
    for value in errors.values():
        if isinstance(value, (list, tuple)) and value:
            return str(value[0])
        if isinstance(value, dict):
            return _first_error(value)
        return str(value)
    return '参数有误'
