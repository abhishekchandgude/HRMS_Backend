from django.db.models import Count, Q
from django.utils import timezone
from rest_framework import mixins, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from apps.audit.mixins import AuditMixin
from apps.audit.mixins import record as audit
from apps.core.mixins import TenantCreateMixin
from apps.core.permissions import HasRole, IsTenantMember, ReadAnyWriteStaff, Role
from apps.employees.views import current_employee

from . import services
from .models import Feedback, Goal, GoalCheckIn, Review, ReviewCycle
from .serializers import (
    CalibrateSerializer,
    FeedbackSerializer,
    GoalCheckInSerializer,
    GoalSerializer,
    ReviewCycleSerializer,
    ReviewInputSerializer,
    ReviewSerializer,
)

STAFF_ONLY = [HasRole(*Role.STAFF)]


def is_staff(request):
    return request.membership.role in Role.STAFF


def can_manage_goals_of(request, employee) -> bool:
    """The employee themselves, anyone up their reporting chain, or HR/admin."""
    if is_staff(request):
        return True
    me = current_employee(request)
    return me is not None and (employee.pk == me.pk or employee.is_managed_by(me))


def review_permissions(request, r) -> dict:
    me = current_employee(request)
    staff = is_staff(request)
    is_subject = me is not None and r.employee_id == me.pk
    active = r.cycle.status == ReviewCycle.Status.ACTIVE
    done = r.status == Review.Status.COMPLETED
    return {
        "self_review": bool(is_subject and active and r.status == Review.Status.PENDING_SELF),
        "manager_review": bool(
            not is_subject
            and active
            and r.status == Review.Status.PENDING_MANAGER
            and (staff or (me is not None and r.reviewer_id == me.pk))
        ),
        "calibrate": bool(staff and not is_subject and done),
        "share": bool(staff and not is_subject and done and not r.shared_with_employee),
    }


# --------------------------------------------------------------------------- goals
class GoalViewSet(AuditMixin, viewsets.ModelViewSet):
    """`?scope=mine` my goals, `?scope=team` my reports' goals; default = everything I may see."""

    serializer_class = GoalSerializer
    permission_classes = [IsTenantMember]
    filterset_fields = ("employee", "cycle", "status")
    search_fields = ("title", "employee__first_name", "employee__last_name")
    ordering_fields = ("due_date", "progress", "created_at", "weight")

    def get_queryset(self):
        qs = Goal.objects.select_related(
            "employee__department", "employee__designation", "cycle"
        ).prefetch_related("check_ins__author")
        me = current_employee(self.request)
        if not is_staff(self.request):
            if me is None:
                return qs.none()
            qs = qs.filter(Q(employee=me) | Q(employee__manager=me) | Q(employee__manager__manager=me))
        scope = self.request.query_params.get("scope")
        if scope == "mine":
            qs = qs.filter(employee=me) if me else qs.none()
        elif scope == "team":
            qs = qs.filter(employee__manager=me) if me else qs.none()
        return qs

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        if getattr(self.request, "membership", None):
            ctx["default_employee"] = current_employee(self.request)
        return ctx

    def perform_create(self, serializer):
        target = serializer.validated_data.get("employee") or current_employee(self.request)
        if target is None:
            raise ValidationError({"employee": ["Your account is not linked to an employee profile."]})
        if not can_manage_goals_of(self.request, target):
            raise PermissionDenied("You can only set goals for yourself or your team.")
        serializer.validated_data["employee"] = target
        serializer.save(employee=target, created_by=self.request.user)
        audit(self.request, "create", serializer.instance)
        me = current_employee(self.request)
        if target.user_id and (me is None or me.pk != target.pk):
            services.perf_notify(
                target.user, title=f"New goal set for you: {serializer.instance.title}", email=False
            )

    def perform_update(self, serializer):
        goal = serializer.instance
        if not can_manage_goals_of(self.request, goal.employee):
            raise PermissionDenied()
        new_owner = serializer.validated_data.get("employee")
        if (
            new_owner
            and new_owner.pk != goal.employee_id
            and not can_manage_goals_of(self.request, new_owner)
        ):
            raise PermissionDenied("You can only assign goals to yourself or your team.")
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        if not can_manage_goals_of(self.request, instance.employee):
            raise PermissionDenied()
        super().perform_destroy(instance)

    @action(detail=True, methods=["get", "post"], url_path="check-ins")
    def check_ins(self, request, pk=None):
        goal = self.get_object()
        if request.method == "GET":
            return Response(GoalCheckInSerializer(goal.check_ins.select_related("author"), many=True).data)
        if not can_manage_goals_of(request, goal.employee):
            raise PermissionDenied()
        ser = GoalCheckInSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        status = d.get("status") or (Goal.Status.COMPLETED if d["progress"] == 100 else goal.status)
        if status == Goal.Status.NOT_STARTED and d["progress"] > 0:
            status = Goal.Status.ON_TRACK
        GoalCheckIn.objects.create(
            goal=goal,
            author=request.user,
            created_by=request.user,
            progress=d["progress"],
            status=status,
            note=d.get("note", ""),
        )
        goal.progress = d["progress"]
        goal.status = status
        goal.save(update_fields=["progress", "status", "updated_at"])
        audit(request, "update", goal, changes={"check_in": {"progress": goal.progress, "status": status}})
        me = current_employee(request)
        if me is not None and me.pk == goal.employee_id:
            mgr = goal.employee.manager
            if mgr and mgr.user_id:
                services.perf_notify(
                    mgr.user,
                    title=f"{goal.employee.full_name} checked in on a goal",
                    body=f"{goal.title}: {goal.progress}%",
                    email=False,
                )
        elif goal.employee.user_id:
            services.perf_notify(
                goal.employee.user,
                title=f"Check-in added to your goal: {goal.title}",
                body=d.get("note", "")[:200],
                email=False,
            )
        goal = self.get_queryset().get(pk=goal.pk)
        return Response(GoalSerializer(goal, context=self.get_serializer_context()).data, status=201)


# --------------------------------------------------------------------------- cycles
class ReviewCycleViewSet(AuditMixin, TenantCreateMixin, viewsets.ModelViewSet):
    serializer_class = ReviewCycleSerializer
    permission_classes = [ReadAnyWriteStaff]
    filterset_fields = ("status",)
    search_fields = ("name",)

    def get_queryset(self):
        qs = ReviewCycle.objects.prefetch_related("departments").annotate(
            review_count=Count("reviews", distinct=True),
            completed_count=Count(
                "reviews", filter=Q(reviews__status=Review.Status.COMPLETED), distinct=True
            ),
        ).order_by("-period_start", "name")  # Meta.ordering is dropped in GROUP BY queries
        if is_staff(self.request):
            return qs
        return qs.exclude(status=ReviewCycle.Status.DRAFT)

    def perform_destroy(self, instance):
        if instance.status != ReviewCycle.Status.DRAFT:
            raise ValidationError({"detail": ["Only draft cycles can be deleted; close it instead."]})
        super().perform_destroy(instance)

    def _fresh(self, cycle):
        return self.get_serializer(self.get_queryset().get(pk=cycle.pk)).data

    @action(detail=True, methods=["post"], permission_classes=STAFF_ONLY)
    def launch(self, request, pk=None):
        cycle = self.get_object()
        if not cycle.questions:
            raise ValidationError({"questions": ["Add at least one question before launching."]})
        n = services.launch(cycle, request.tenant, actor=request.user)
        audit(request, "launch", cycle, changes={"reviews_created": n})
        return Response(self._fresh(cycle))

    @action(detail=True, methods=["post"], permission_classes=STAFF_ONLY)
    def close(self, request, pk=None):
        cycle = self.get_object()
        services.close(cycle, request.tenant)
        audit(request, "close", cycle)
        return Response(self._fresh(cycle))

    @action(detail=True, methods=["get"], permission_classes=STAFF_ONLY)
    def report(self, request, pk=None):
        cycle = self.get_object()
        return Response({"cycle": self._fresh(cycle), **services.report(cycle)})


# --------------------------------------------------------------------------- reviews
class ReviewViewSet(viewsets.ReadOnlyModelViewSet):
    """`?scope=mine` | `team` (my reports / reviews I give) | `to_review` (awaiting my manager review)."""

    serializer_class = ReviewSerializer
    permission_classes = [IsTenantMember]
    filterset_fields = ("cycle", "status", "employee", "shared_with_employee")
    search_fields = ("employee__first_name", "employee__last_name", "employee__employee_code")
    ordering_fields = ("status", "created_at", "employee__first_name")

    def get_queryset(self):
        qs = Review.objects.select_related(
            "cycle",
            "employee__department",
            "employee__designation",
            "reviewer__department",
            "reviewer__designation",
            "employee__user",
            "reviewer__user",
        )
        me = current_employee(self.request)
        staff = is_staff(self.request)
        if not staff:
            if me is None:
                return qs.none()
            qs = qs.filter(Q(employee=me) | Q(reviewer=me) | Q(employee__manager=me))
        scope = self.request.query_params.get("scope")
        if scope == "mine":
            qs = qs.filter(employee=me) if me else qs.none()
        elif scope == "team":
            qs = (
                (qs.filter(Q(reviewer=me) | Q(employee__manager=me)).exclude(employee=me))
                if me
                else qs.none()
            )
        elif scope == "to_review":
            mine = Q(reviewer=me) if me else Q(pk__in=[])
            if staff:
                mine |= Q(reviewer__isnull=True)
            qs = qs.filter(
                mine, status=Review.Status.PENDING_MANAGER, cycle__status=ReviewCycle.Status.ACTIVE
            )
            if me:
                qs = qs.exclude(employee=me)
        return qs

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        if getattr(self.request, "membership", None):
            ctx["me"] = current_employee(self.request)
            ctx["is_staff"] = is_staff(self.request)
            ctx["with_goals"] = self.action != "list"
        return ctx

    def _respond(self, review):
        review = self.get_queryset().get(pk=review.pk)
        return Response(self.get_serializer(review).data)

    @action(detail=True, methods=["post"], url_path="self-review")
    def self_review(self, request, pk=None):
        review = self.get_object()
        if not review_permissions(request, review)["self_review"]:
            raise PermissionDenied("Only the employee can write their self-review while it is open.")
        ser = ReviewInputSerializer(data=request.data, context={"cycle": review.cycle})
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        if "answers" in d:
            review.self_answers = d["answers"]
        if "rating" in d:
            review.self_rating = d["rating"]
        if d["submit"]:
            if len(review.self_answers) != len(review.cycle.questions):
                raise ValidationError({"answers": ["Answer every question before submitting."]})
            if review.self_rating is None:
                raise ValidationError({"rating": ["A rating is required to submit."]})
            review.status = Review.Status.PENDING_MANAGER
            review.self_submitted_at = timezone.now()
        review.save()
        if d["submit"]:
            audit(request, "submit", review, changes={"stage": "self_review"})
            for u in services.reviewer_users(review, request.tenant):
                services.perf_notify(
                    u,
                    title=f"{review.employee.full_name} submitted their self-review",
                    body=f"{review.cycle.name}: your review is now due.",
                )
        return self._respond(review)

    @action(detail=True, methods=["post"], url_path="manager-review")
    def manager_review(self, request, pk=None):
        review = self.get_object()
        if not review_permissions(request, review)["manager_review"]:
            raise PermissionDenied(
                "Only the reviewer or HR can write the manager review once the self-review is in."
            )
        ser = ReviewInputSerializer(data=request.data, context={"cycle": review.cycle})
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        if "answers" in d:
            review.manager_answers = d["answers"]
        if "rating" in d:
            review.manager_rating = d["rating"]
        if "comments" in d:
            review.manager_comments = d["comments"]
        if d["submit"]:
            if len(review.manager_answers) != len(review.cycle.questions):
                raise ValidationError({"answers": ["Answer every question before submitting."]})
            if review.manager_rating is None:
                raise ValidationError({"rating": ["A rating is required to submit."]})
            review.status = Review.Status.COMPLETED
            review.manager_submitted_at = timezone.now()
        review.save()
        if d["submit"]:
            audit(request, "submit", review, changes={"stage": "manager_review"})
            if review.employee.user_id:
                services.perf_notify(
                    review.employee.user,
                    title=f"Your {review.cycle.name} review is complete",
                    body="HR will share the results with you.",
                    email=False,
                )
        return self._respond(review)

    @action(detail=True, methods=["post"])
    def calibrate(self, request, pk=None):
        review = self.get_object()
        if not review_permissions(request, review)["calibrate"]:
            raise PermissionDenied("Only HR can calibrate a completed review (not their own).")
        ser = CalibrateSerializer(data=request.data, context={"cycle": review.cycle})
        ser.is_valid(raise_exception=True)
        before = review.final_rating
        review.final_rating = ser.validated_data["final_rating"]
        review.hr_comments = ser.validated_data["hr_comments"]
        review.calibrated_by = request.user
        review.calibrated_at = timezone.now()
        review.save()
        audit(
            request,
            "calibrate",
            review,
            changes={"final_rating": {"from": before, "to": review.final_rating}},
        )
        return self._respond(review)

    @action(detail=True, methods=["post"])
    def share(self, request, pk=None):
        review = self.get_object()
        if not review_permissions(request, review)["share"]:
            raise PermissionDenied("Only HR can share a completed review.")
        review.shared_with_employee = True
        review.shared_at = timezone.now()
        review.save(update_fields=["shared_with_employee", "shared_at", "updated_at"])
        audit(request, "share", review)
        if review.employee.user_id:
            services.perf_notify(
                review.employee.user,
                title=f"Your {review.cycle.name} review has been shared",
                body="You can now see your manager's rating and comments.",
            )
        return self._respond(review)


# --------------------------------------------------------------------------- feedback
class FeedbackViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """`?direction=given` | `received` | `team`. Recipients never see "private to manager" notes."""

    serializer_class = FeedbackSerializer
    permission_classes = [IsTenantMember]
    filterset_fields = ("kind", "recipient", "giver", "visibility")
    search_fields = ("message",)

    def get_queryset(self):
        qs = Feedback.objects.select_related(
            "giver__department", "giver__designation", "recipient__department", "recipient__designation"
        )
        me = current_employee(self.request)
        visible_to_recipient = Q(recipient=me, visibility=Feedback.Visibility.RECIPIENT_AND_MANAGER)
        if not is_staff(self.request):
            if me is None:
                return qs.none()
            qs = qs.filter(Q(giver=me) | visible_to_recipient | Q(recipient__manager=me))
        direction = self.request.query_params.get("direction")
        if direction == "given":
            qs = qs.filter(giver=me) if me else qs.none()
        elif direction == "received":
            qs = qs.filter(visible_to_recipient) if me else qs.none()
        elif direction == "team":
            qs = qs.filter(recipient__manager=me) if me else qs.none()
        return qs

    def perform_create(self, serializer):
        me = current_employee(self.request)
        if me is None:
            raise ValidationError({"detail": ["Your account is not linked to an employee profile."]})
        recipient = serializer.validated_data["recipient"]
        if recipient.pk == me.pk:
            raise ValidationError({"recipient": ["You cannot give feedback to yourself."]})
        fb = serializer.save(giver=me, created_by=self.request.user)
        audit(self.request, "create", fb, object_repr=f"Feedback to {recipient.full_name}")
        label = "praise" if fb.kind == Feedback.Kind.PRAISE else "feedback"
        if fb.visibility == Feedback.Visibility.RECIPIENT_AND_MANAGER and recipient.user_id:
            services.perf_notify(
                recipient.user, title=f"{me.full_name} sent you {label}", body=fb.message[:200], email=False
            )
        mgr = recipient.manager
        if mgr and mgr.user_id and mgr.pk != me.pk:
            services.perf_notify(
                mgr.user, title=f"New {label} for {recipient.full_name}", body=fb.message[:200], email=False
            )

    def perform_destroy(self, instance):
        me = current_employee(self.request)
        if not (is_staff(self.request) or (me is not None and instance.giver_id == me.pk)):
            raise PermissionDenied("Only the person who gave feedback can delete it.")
        audit(self.request, "delete", instance, object_repr=f"Feedback to {instance.recipient.full_name}")
        instance.delete()
