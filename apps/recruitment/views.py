from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Count, Prefetch, Q
from django.http import Http404
from django.utils import timezone
from rest_framework import permissions, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from apps.accounts.models import Membership
from apps.audit.mixins import AuditMixin, diff, record, snapshot
from apps.core.files import file_response
from apps.core.mixins import TenantCreateMixin
from apps.core.permissions import HasRole, Role
from apps.core.tenancy import get_current_tenant, tenant_context
from apps.employees.views import current_employee
from apps.notifications.models import Notification
from apps.notifications.services import notify_many
from apps.tenants.models import Tenant

from . import services
from .models import Application, Candidate, Interview, InterviewFeedback, JobOpening, Offer, StageEvent
from .serializers import (
    ApplicationCreateSerializer,
    ApplicationDetailSerializer,
    ApplicationListSerializer,
    CandidateSerializer,
    HireSerializer,
    InterviewFeedbackSerializer,
    InterviewSerializer,
    JobOpeningSerializer,
    MoveStageSerializer,
    OfferSerializer,
    PublicApplySerializer,
    PublicJobDetailSerializer,
    PublicJobSerializer,
)

RECRUITERS = (Role.ADMIN, Role.HR, Role.MANAGER)
ACTIVE = Application.ACTIVE_STAGES
STAGES = [s for s, _ in Application.Stage.choices]


def staff_only():
    return [HasRole(Role.ADMIN, Role.HR)()]


def scope_jobs(request, qs, prefix=""):
    """Managers only see what belongs to jobs they are hiring manager for."""
    if services.is_staff(request):
        return qs
    me = current_employee(request)
    if me is None:
        return qs.none()
    return qs.filter(**{f"{prefix}hiring_manager": me})


def local_now(tenant):
    try:
        return timezone.now().astimezone(ZoneInfo(tenant.timezone))
    except Exception:  # bad tz name: fall back to UTC
        return timezone.now()


def stage_counts(app_qs):
    counts = dict.fromkeys(STAGES, 0)
    for row in app_qs.order_by().values("stage").annotate(n=Count("id")):
        counts[row["stage"]] = row["n"]
    return counts


# =========================================================================== jobs
class JobOpeningViewSet(AuditMixin, TenantCreateMixin, viewsets.ModelViewSet):
    serializer_class = JobOpeningSerializer
    permission_classes = [HasRole(*RECRUITERS)]
    filterset_fields = {
        "status": ["exact", "in"],
        "department": ["exact"],
        "location": ["exact"],
        "employment_type": ["exact"],
        "hiring_manager": ["exact"],
        "is_public": ["exact"],
    }
    search_fields = ("title", "code", "description")
    ordering_fields = ("created_at", "title", "posted_on", "status")
    ordering = ("-created_at",)

    def get_permissions(self):
        if self.action in ("create", "update", "partial_update", "destroy"):
            return staff_only()
        return super().get_permissions()

    def get_queryset(self):
        qs = JobOpening.objects.select_related(
            "department", "designation", "location", "hiring_manager"
        ).annotate(
            applications_count=Count("applications", distinct=True),
            active_count=Count("applications", filter=Q(applications__stage__in=ACTIVE), distinct=True),
            hired_count=Count(
                "applications", filter=Q(applications__stage=Application.Stage.HIRED), distinct=True
            ),
        )
        return scope_jobs(self.request, qs)

    def perform_destroy(self, instance):
        if Application.objects.filter(job=instance).exists():
            raise ValidationError({"detail": ["This job has applications. Close it instead of deleting it."]})
        super().perform_destroy(instance)

    @action(detail=True, methods=["get"])
    def pipeline(self, request, pk=None):
        job = self.get_object()
        apps = Application.objects.filter(job=job).select_related("candidate", "job", "offer")
        return Response(
            {
                "job": JobOpeningSerializer(job, context={"request": request}).data,
                "counts": stage_counts(Application.objects.filter(job=job)),
                "applications": ApplicationListSerializer(apps, many=True).data,
                "can_manage": services.is_staff(request)
                or job.hiring_manager_id == getattr(current_employee(request), "pk", None),
            }
        )


# =========================================================================== candidates
class CandidateViewSet(AuditMixin, viewsets.ModelViewSet):
    serializer_class = CandidateSerializer
    permission_classes = [HasRole(*RECRUITERS)]
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    filterset_fields = {"source": ["exact"], "referred_by": ["exact"]}
    search_fields = ("full_name", "email", "phone", "current_company", "current_title")
    ordering_fields = ("created_at", "full_name", "total_experience")
    ordering = ("-created_at",)

    def get_permissions(self):
        if self.action in ("create", "update", "partial_update", "destroy"):
            return staff_only()
        return super().get_permissions()

    def get_queryset(self):
        qs = Candidate.objects.select_related("referred_by").annotate(
            applications_count=Count("applications", distinct=True)
        )
        if not services.is_staff(self.request):
            me = current_employee(self.request)
            q = Q(applications__interviews__interviewers=self.request.user)
            if me is not None:
                q |= Q(applications__job__hiring_manager=me)
            qs = qs.filter(q).distinct()
        tag = self.request.query_params.get("tag")
        if tag:
            qs = qs.filter(tags__contains=[tag])
        job = self.request.query_params.get("job")
        if job:
            qs = qs.filter(applications__job_id=job).distinct()
        return qs

    def perform_create(self, serializer):
        job = serializer.validated_data.pop("job", None)
        if job is not None and job.status == JobOpening.Status.CLOSED:
            raise ValidationError({"job": ["This job is closed."]})
        cand = serializer.save(tenant=get_current_tenant(), created_by=self.request.user)
        record(self.request, "create", cand, changes={"after": snapshot(cand)})
        if job is not None:
            services.create_application(cand, job, by=self.request.user, note="Added by recruiter")

    def perform_update(self, serializer):
        serializer.validated_data.pop("job", None)
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        if Application.objects.filter(candidate=instance, stage=Application.Stage.HIRED).exists():
            raise ValidationError({"detail": ["This candidate was hired; their record is kept."]})
        super().perform_destroy(instance)

    @action(detail=True, methods=["get"])
    def resume(self, request, pk=None):
        """The resume, for HR and for managers who may see this candidate."""
        return file_response(self.get_object().resume)

    @action(detail=True, methods=["get"])
    def applications(self, request, pk=None):
        cand = self.get_object()
        qs = Application.objects.filter(candidate=cand).select_related("candidate", "job", "offer")
        if not services.is_staff(request):
            me = current_employee(request)
            q = Q(interviews__interviewers=request.user)
            if me is not None:
                q |= Q(job__hiring_manager=me)
            qs = qs.filter(q).distinct()
        return Response(ApplicationListSerializer(qs, many=True).data)


# =========================================================================== applications
class ApplicationViewSet(viewsets.ModelViewSet):
    permission_classes = [HasRole(*RECRUITERS)]
    http_method_names = ["get", "post", "patch", "head", "options"]
    filterset_fields = {"job": ["exact"], "stage": ["exact", "in"], "candidate": ["exact"]}
    search_fields = ("candidate__full_name", "candidate__email", "job__title")
    ordering_fields = ("applied_at", "stage_changed_at", "rating")
    ordering = ("-applied_at",)

    def get_permissions(self):
        if self.action in ("create", "hire"):
            return staff_only()
        return super().get_permissions()

    def get_queryset(self):
        qs = Application.objects.select_related(
            "candidate__referred_by",
            "job__department",
            "job__designation",
            "job__location",
            "job__hiring_manager",
            "offer",
            "hired_employee",
        )
        # history/interviews are prefetched in _detail(); adding the same lookups here as well
        # made Django raise "lookup was already seen with a different queryset" (a 500).
        if not services.is_staff(self.request):
            me = current_employee(self.request)
            q = Q(interviews__interviewers=self.request.user)
            if me is not None:
                q |= Q(job__hiring_manager=me)
            qs = qs.filter(q).distinct()
        return qs

    def get_serializer_class(self):
        if self.action == "create":
            return ApplicationCreateSerializer
        if self.action == "retrieve":
            return ApplicationDetailSerializer
        return ApplicationListSerializer

    def _detail(self, app):
        app = (
            self.get_queryset()
            .prefetch_related(
                Prefetch("history", queryset=StageEvent.objects.select_related("by")),
                Prefetch(
                    "interviews",
                    queryset=Interview.objects.select_related("application__candidate", "application__job")
                    .prefetch_related("interviewers", "feedback__interviewer")
                    .order_by("scheduled_at"),
                ),
            )
            .get(pk=app.pk)
        )
        me = current_employee(self.request)
        ctx = {"request": self.request, "can_manage": services.can_manage_application(self.request, app, me)}
        return ApplicationDetailSerializer(app, context=ctx).data

    def retrieve(self, request, *args, **kwargs):
        return Response(self._detail(self.get_object()))

    def create(self, request, *args, **kwargs):
        ser = ApplicationCreateSerializer(data=request.data, context={"request": request})
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        app = services.create_application(
            d["candidate"], d["job"], by=request.user, cover_letter=d.get("cover_letter", "")
        )
        record(request, "create", app)
        return Response(self._detail(app), status=201)

    def partial_update(self, request, *args, **kwargs):
        app = self.get_object()
        if not services.can_manage_application(request, app, current_employee(request)):
            raise PermissionDenied("Only HR or the hiring manager can rate this application.")
        rating = request.data.get("rating")
        if rating in (None, ""):
            app.rating = None
        else:
            try:
                rating = int(rating)
            except (TypeError, ValueError):
                raise ValidationError({"rating": ["Enter a number from 1 to 5."]}) from None
            if not 1 <= rating <= 5:
                raise ValidationError({"rating": ["Enter a number from 1 to 5."]})
            app.rating = rating
        app.save(update_fields=["rating", "updated_at"])
        return Response(self._detail(app))

    def update(self, request, *args, **kwargs):
        if not kwargs.get("partial"):
            raise ValidationError({"detail": ["Use PATCH to rate, or the move / hire actions."]})
        return self.partial_update(request, *args, **kwargs)

    @action(detail=True, methods=["post"])
    def move(self, request, pk=None):
        app = self.get_object()
        if not services.can_manage_application(request, app, current_employee(request)):
            raise PermissionDenied("Only HR or the job's hiring manager can move this candidate.")
        ser = MoveStageSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        if app.stage == Application.Stage.HIRED:
            raise ValidationError(
                {"stage": ["This candidate has been hired; the stage can no longer change."]}
            )
        if d["stage"] == app.stage:
            raise ValidationError({"stage": ["The application is already in this stage."]})
        if d["stage"] == Application.Stage.OFFER and not services.is_staff(request):
            if not Offer.objects.filter(application=app).exists():
                raise ValidationError({"stage": ["HR prepares the offer; ask them to move this candidate."]})
        before = app.stage
        services.set_stage(
            app,
            d["stage"],
            by=request.user,
            note=d["note"],
            rejection_reason=d["rejection_reason"] if d["stage"] == Application.Stage.REJECTED else None,
        )
        record(request, "update", app, changes={"stage": {"from": before, "to": d["stage"]}})
        return Response(self._detail(app))

    @action(detail=True, methods=["post"])
    def hire(self, request, pk=None):
        app = self.get_object()
        ser = HireSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        emp, invitation, job_closed = services.hire(
            app,
            request=request,
            tenant=request.tenant,
            send_invite=d["send_invite"],
            override=d["override"],
            date_joined=d.get("date_joined"),
        )
        return Response(
            {
                "employee_id": str(emp.pk),
                "employee_code": emp.employee_code,
                "invitation_sent": invitation is not None,
                "job_closed": job_closed,
                "application": self._detail(app),
            },
            status=201,
        )


# =========================================================================== interviews
class InterviewViewSet(AuditMixin, TenantCreateMixin, viewsets.ModelViewSet):
    serializer_class = InterviewSerializer
    permission_classes = [HasRole(*RECRUITERS)]
    filterset_fields = {"application": ["exact"], "status": ["exact", "in"], "mode": ["exact"]}
    ordering_fields = ("scheduled_at", "created_at")
    ordering = ("scheduled_at",)

    def get_permissions(self):
        if self.action in ("create", "update", "partial_update", "destroy"):
            return staff_only()
        return super().get_permissions()

    def get_queryset(self):
        qs = Interview.objects.select_related("application__candidate", "application__job").prefetch_related(
            "interviewers", "feedback__interviewer"
        )
        if not services.is_staff(self.request):
            qs = qs.filter(interviewers=self.request.user).distinct()
        p = self.request.query_params
        if p.get("upcoming") in ("1", "true"):
            qs = qs.filter(status=Interview.Status.SCHEDULED, scheduled_at__gte=timezone.now())
        if p.get("job"):
            qs = qs.filter(application__job_id=p["job"])
        if p.get("mine") in ("1", "true"):
            qs = qs.filter(interviewers=self.request.user).distinct()
        return qs

    def perform_create(self, serializer):
        super().perform_create(serializer)
        interview = serializer.instance
        app = interview.application
        if app.stage in (Application.Stage.APPLIED, Application.Stage.SCREENING):
            services.set_stage(
                app,
                Application.Stage.INTERVIEW,
                by=self.request.user,
                note=f"{interview.round_name} scheduled",
            )
        services.notify_interviewers(interview, list(interview.interviewers.all()))

    def perform_update(self, serializer):
        before = snapshot(serializer.instance)
        old_ids = set(serializer.instance.interviewers.values_list("id", flat=True))
        old_when = serializer.instance.scheduled_at
        interview = serializer.save()
        record(self.request, "update", interview, changes=diff(before, snapshot(interview)))
        current = list(interview.interviewers.all())
        added = [u for u in current if u.pk not in old_ids]
        if added:
            services.notify_interviewers(interview, added)
        if interview.scheduled_at != old_when and interview.status == Interview.Status.SCHEDULED:
            others = [u for u in current if u.pk in old_ids]
            if others:
                services.notify_interviewers(interview, others)

    @action(detail=True, methods=["post"])
    def feedback(self, request, pk=None):
        interview = self.get_object()
        if not interview.interviewers.filter(pk=request.user.pk).exists():
            raise PermissionDenied("Only the interviewers can submit feedback for this interview.")
        if interview.status == Interview.Status.CANCELLED:
            raise ValidationError({"detail": ["This interview was cancelled."]})
        existing = InterviewFeedback.objects.filter(interview=interview, interviewer=request.user).first()
        ser = InterviewFeedbackSerializer(existing, data=request.data, context={"request": request})
        ser.is_valid(raise_exception=True)
        if existing:
            ser.save()
        else:
            ser.save(
                interview=interview,
                interviewer=request.user,
                tenant=get_current_tenant(),
                created_by=request.user,
            )
        given = InterviewFeedback.objects.filter(interview=interview).values("interviewer").distinct().count()
        if interview.status == Interview.Status.SCHEDULED and given >= interview.interviewers.count():
            interview.status = Interview.Status.COMPLETED
            interview.save(update_fields=["status", "updated_at"])
        record(request, "update", interview, changes={"feedback_by": request.user.email})
        mgr = services.hiring_manager_user(interview.application.job)
        if mgr is not None and mgr.pk != request.user.pk:
            notify_many(
                [mgr],
                kind=Notification.Kind.RECRUITMENT,
                title=f"Interview feedback: {interview.application.candidate.full_name}",
                body=f"{request.user.full_name} submitted feedback for {interview.round_name}.",
                link=f"/recruitment/applications/{interview.application_id}",
            )
        interview = self.get_queryset().get(pk=interview.pk)
        return Response(InterviewSerializer(interview, context={"request": request}).data)

    @action(detail=False, methods=["get"])
    def mine(self, request):
        """Interviews I sit on: upcoming ones and past ones still waiting for my feedback."""
        now = timezone.now()
        qs = (
            Interview.objects.select_related("application__candidate", "application__job")
            .prefetch_related("interviewers", "feedback__interviewer")
            .filter(
                interviewers=request.user,
                status__in=(Interview.Status.SCHEDULED, Interview.Status.COMPLETED),
            )
            .filter(Q(scheduled_at__gte=now) | ~Q(feedback__interviewer=request.user))
            .distinct()
            .order_by("scheduled_at")[:50]
        )
        return Response(InterviewSerializer(qs, many=True, context={"request": request}).data)


# =========================================================================== offers
class OfferViewSet(AuditMixin, TenantCreateMixin, viewsets.ModelViewSet):
    serializer_class = OfferSerializer
    permission_classes = [HasRole(Role.ADMIN, Role.HR)]
    filterset_fields = {"application": ["exact"], "status": ["exact", "in"]}
    ordering = ("-created_at",)

    def get_queryset(self):
        return Offer.objects.select_related("application__candidate", "application__job")

    def _apply_status_side_effects(self, offer, old_status):
        if offer.status == old_status:
            return
        now = timezone.now()
        fields = []
        if offer.status == Offer.Status.SENT and not offer.sent_at:
            offer.sent_at, fields = now, ["sent_at"]
        if offer.status in (Offer.Status.ACCEPTED, Offer.Status.DECLINED):
            offer.responded_at, fields = now, [*fields, "responded_at"]
            if not offer.sent_at:
                offer.sent_at, fields = now, [*fields, "sent_at"]
        if fields:
            offer.save(update_fields=[*fields, "updated_at"])
        app = offer.application
        if offer.status == Offer.Status.ACCEPTED:
            job = app.job
            notify_many(
                [services.hiring_manager_user(job), *services.hr_users(self.request.tenant)],
                kind=Notification.Kind.RECRUITMENT,
                title=f"Offer accepted: {app.candidate.full_name}",
                body=f"{app.candidate.full_name} accepted the offer for {job.title}. Ready to hire.",
                link=f"/recruitment/applications/{app.pk}",
            )

    def perform_create(self, serializer):
        super().perform_create(serializer)
        offer = serializer.instance
        app = offer.application
        if app.stage in (Application.Stage.APPLIED, Application.Stage.SCREENING, Application.Stage.INTERVIEW):
            services.set_stage(app, Application.Stage.OFFER, by=self.request.user, note="Offer prepared")
        self._apply_status_side_effects(offer, Offer.Status.DRAFT)

    def perform_update(self, serializer):
        old_status = serializer.instance.status
        super().perform_update(serializer)
        self._apply_status_side_effects(serializer.instance, old_status)

    def perform_destroy(self, instance):
        if instance.application.stage == Application.Stage.HIRED:
            raise ValidationError({"detail": ["The candidate has been hired; the offer is kept."]})
        super().perform_destroy(instance)


# =========================================================================== dashboard & lookups
class DashboardView(APIView):
    permission_classes = [HasRole(*RECRUITERS)]

    def get(self, request):
        tenant = request.tenant
        jobs = scope_jobs(request, JobOpening.objects.all())
        apps = Application.objects.filter(job__in=jobs)
        interviews = Interview.objects.all()
        if not services.is_staff(request):
            interviews = interviews.filter(
                Q(application__job__in=jobs) | Q(interviewers=request.user)
            ).distinct()
        now = local_now(tenant)
        week_start = datetime.combine(now.date() - timedelta(days=now.weekday()), time.min, tzinfo=now.tzinfo)
        month_start = datetime.combine(now.date().replace(day=1), time.min, tzinfo=now.tzinfo)
        upcoming = (
            interviews.filter(status=Interview.Status.SCHEDULED, scheduled_at__gte=timezone.now())
            .select_related("application__candidate", "application__job")
            .prefetch_related("interviewers", "feedback__interviewer")
            .order_by("scheduled_at")[:8]
        )
        offers = Offer.objects.filter(application__job__in=jobs)
        return Response(
            {
                "open_jobs": jobs.filter(status=JobOpening.Status.OPEN).count(),
                "active_candidates": apps.filter(stage__in=ACTIVE).values("candidate").distinct().count(),
                "interviews_this_week": interviews.filter(
                    scheduled_at__gte=week_start, scheduled_at__lt=week_start + timedelta(days=7)
                )
                .exclude(status=Interview.Status.CANCELLED)
                .count(),
                "offers_pending": offers.filter(status__in=(Offer.Status.DRAFT, Offer.Status.SENT)).count(),
                "hires_this_month": apps.filter(
                    stage=Application.Stage.HIRED, stage_changed_at__gte=month_start
                ).count(),
                "stage_counts": stage_counts(apps),
                "upcoming_interviews": InterviewSerializer(
                    upcoming, many=True, context={"request": request}
                ).data,
            }
        )


class InterviewersView(APIView):
    """Members who may interview: admins, HR and managers."""

    permission_classes = [HasRole(*RECRUITERS)]

    def get(self, request):
        rows = (
            Membership.objects.filter(
                tenant=request.tenant, is_active=True, role__in=Role.APPROVERS, user__is_active=True
            )
            .select_related("user")
            .order_by("user__first_name", "user__last_name")
        )
        return Response(
            [
                {"id": str(m.user_id), "full_name": m.user.full_name, "email": m.user.email, "role": m.role}
                for m in rows
            ]
        )


# =========================================================================== public careers
class ApplyThrottle(AnonRateThrottle):
    scope = "recruitment_apply"
    rate = "10/hour"


class PublicCareersMixin:
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def get_tenant(self, slug):
        tenant = Tenant.objects.filter(slug=slug).first()
        if tenant is None or not tenant.is_active:
            raise Http404("Company not found.")
        return tenant

    def company(self, request, tenant):
        logo = None
        if tenant.logo:
            try:
                logo = request.build_absolute_uri(tenant.logo.url)
            except ValueError:
                logo = None
        return {"name": tenant.name, "slug": tenant.slug, "logo": logo, "website": tenant.website or None}

    @staticmethod
    def public_jobs():
        return JobOpening.objects.filter(status=JobOpening.Status.OPEN, is_public=True).select_related(
            "department", "location"
        )


class PublicJobListView(PublicCareersMixin, APIView):
    def get(self, request, slug):
        tenant = self.get_tenant(slug)
        with tenant_context(tenant):
            jobs = self.public_jobs().order_by("-posted_on", "-created_at")
            p = request.query_params
            if p.get("department"):
                jobs = jobs.filter(department__name__iexact=p["department"])
            if p.get("location"):
                jobs = jobs.filter(location__name__iexact=p["location"])
            if p.get("employment_type"):
                jobs = jobs.filter(employment_type=p["employment_type"])
            data = PublicJobSerializer(jobs, many=True).data
        return Response({"company": self.company(request, tenant), "jobs": data})


class PublicJobDetailView(PublicCareersMixin, APIView):
    def get(self, request, slug, pk):
        tenant = self.get_tenant(slug)
        with tenant_context(tenant):
            job = self.public_jobs().filter(pk=pk).first()
            if job is None:
                raise Http404("This job is not open any more.")
            data = PublicJobDetailSerializer(job).data
        return Response({"company": self.company(request, tenant), "job": data})


class PublicApplyView(PublicCareersMixin, APIView):
    parser_classes = [MultiPartParser, FormParser]
    throttle_classes = [ApplyThrottle]

    SUCCESS = "Thanks for applying! The hiring team will review your application and get back to you."

    def post(self, request, slug, pk):
        tenant = self.get_tenant(slug)
        with tenant_context(tenant):
            job = self.public_jobs().select_related("hiring_manager__user").filter(pk=pk).first()
            if job is None:
                raise Http404("This job is not open any more.")
            ser = PublicApplySerializer(data=request.data)
            ser.is_valid(raise_exception=True)
            d = ser.validated_data
            if d["website"]:
                # honeypot filled in: pretend it worked, store nothing
                return Response({"detail": self.SUCCESS, "already_applied": False}, status=201)
            cand = services.find_candidate(d["email"])
            if cand is not None and Application.objects.filter(candidate=cand, job=job).exists():
                return Response(
                    {
                        "detail": "You have already applied for this position. "
                        "We have your application and will be in touch.",
                        "already_applied": True,
                    },
                    status=200,
                )
            if cand is None:
                cand = Candidate.objects.create(
                    full_name=d["name"],
                    email=d["email"],
                    phone=d["phone"],
                    linkedin_url=d["linkedin_url"],
                    source=Candidate.Source.CAREERS_PAGE,
                    resume=d["resume"],
                )
            else:
                # returning candidate: keep their record, refresh contact details and resume
                cand.resume = d["resume"]
                cand.phone = d["phone"] or cand.phone
                cand.linkedin_url = d["linkedin_url"] or cand.linkedin_url
                cand.save()
            app = services.create_application(
                cand, job, cover_letter=d["cover_letter"], source_label="the careers page"
            )
            services.notify_new_application(app, tenant)
        return Response({"detail": self.SUCCESS, "already_applied": False}, status=201)
