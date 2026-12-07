from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.accounts.models import Membership
from apps.core.permissions import Role
from apps.employees.models import Employee
from apps.notifications.models import Notification
from apps.notifications.services import notify

from .models import Review, ReviewCycle

LINK = "/performance"


def perf_notify(user, *, title, body="", email=True, link=LINK, tenant=None):
    if user is None or not user.is_active:
        return None
    return notify(
        user,
        kind=Notification.Kind.PERFORMANCE,
        title=title,
        body=body,
        link=link,
        email=email,
        tenant=tenant,
    )


def staff_users(tenant, exclude_user_id=None):
    qs = Membership.objects.filter(
        tenant=tenant, is_active=True, role__in=Role.STAFF, user__is_active=True
    ).select_related("user")
    if exclude_user_id:
        qs = qs.exclude(user_id=exclude_user_id)
    return [m.user for m in qs]


def reviewer_users(review, tenant):
    """Who completes the manager review: the reviewer, else every HR/admin."""
    if review.reviewer_id and review.reviewer.user_id:
        return [review.reviewer.user]
    return staff_users(tenant, exclude_user_id=review.employee.user_id)


def _eligible(cycle):
    qs = Employee.objects.exclude(status=Employee.Status.EXITED).select_related("manager", "user")
    dept_ids = list(cycle.departments.values_list("id", flat=True))
    if dept_ids:
        qs = qs.filter(department_id__in=dept_ids)
    return qs


@transaction.atomic
def launch(cycle, tenant, actor=None):
    if cycle.status != ReviewCycle.Status.DRAFT:
        raise ValidationError({"detail": ["Only a draft cycle can be launched."]})
    employees = list(_eligible(cycle))
    if not employees:
        raise ValidationError({"detail": ["No active employees match this cycle."]})
    reviews = []
    for e in employees:
        manager = e.manager
        reviewer = (
            manager if manager and manager.pk != e.pk and manager.status != Employee.Status.EXITED else None
        )
        reviews.append(Review(tenant=tenant, created_by=actor, cycle=cycle, employee=e, reviewer=reviewer))
    Review.objects.bulk_create(reviews, ignore_conflicts=True)
    cycle.status = ReviewCycle.Status.ACTIVE
    cycle.launched_at = timezone.now()
    cycle.save(update_fields=["status", "launched_at", "updated_at"])

    due = f" Self-review due {cycle.self_review_due:%d %b %Y}." if cycle.self_review_due else ""
    to_review: dict = {}
    for e in employees:
        if e.user_id:
            perf_notify(
                e.user,
                title=f"Self-review open: {cycle.name}",
                body=f"Reflect on {cycle.period_start:%d %b %Y} to {cycle.period_end:%d %b %Y}.{due}",
                tenant=tenant,
            )
        r_mgr = e.manager if e.manager_id and e.manager_id != e.pk else None
        if r_mgr and r_mgr.user_id and r_mgr.status != Employee.Status.EXITED:
            to_review.setdefault(r_mgr.user_id, [r_mgr.user, 0])[1] += 1
    for user, n in to_review.values():
        perf_notify(
            user,
            title=f"{n} review(s) to complete in {cycle.name}",
            body="You will be asked for your review once each self-review is submitted.",
            email=False,
            tenant=tenant,
        )
    return len(reviews)


def close(cycle, tenant):
    if cycle.status != ReviewCycle.Status.ACTIVE:
        raise ValidationError({"detail": ["Only an active cycle can be closed."]})
    cycle.status = ReviewCycle.Status.CLOSED
    cycle.closed_at = timezone.now()
    cycle.save(update_fields=["status", "closed_at", "updated_at"])
    completed = cycle.reviews.filter(status=Review.Status.COMPLETED).select_related("employee__user")
    for r in completed:
        if r.employee.user_id:
            perf_notify(
                r.employee.user,
                title=f"Your {cycle.name} review results are available",
                email=False,
                tenant=tenant,
            )


def report(cycle):
    reviews = list(cycle.reviews.select_related("employee__department"))
    counts = {s: 0 for s in Review.Status.values}
    by_dept: dict = {}
    distribution = {str(i): 0 for i in range(1, cycle.rating_scale + 1)}
    self_r, mgr_r, final_r = [], [], []
    shared = 0
    for r in reviews:
        counts[r.status] += 1
        name = r.employee.department.name if r.employee.department_id else "No department"
        d = by_dept.setdefault(name, {"department": name, "total": 0, "completed": 0})
        d["total"] += 1
        if r.status == Review.Status.COMPLETED:
            d["completed"] += 1
        if r.self_rating:
            self_r.append(r.self_rating)
        if r.manager_rating:
            mgr_r.append(r.manager_rating)
        rating = r.final_rating or r.manager_rating
        if r.final_rating:
            final_r.append(r.final_rating)
        if rating and str(rating) in distribution:
            distribution[str(rating)] += 1
        shared += r.shared_with_employee

    def avg(xs):
        return round(sum(xs) / len(xs), 2) if xs else None

    total = len(reviews)
    return {
        "total": total,
        "pending_self": counts[Review.Status.PENDING_SELF],
        "pending_manager": counts[Review.Status.PENDING_MANAGER],
        "completed": counts[Review.Status.COMPLETED],
        "shared": shared,
        "completion_pct": round(100 * counts[Review.Status.COMPLETED] / total) if total else 0,
        "avg_self_rating": avg(self_r),
        "avg_manager_rating": avg(mgr_r),
        "avg_final_rating": avg(final_r),
        "rating_distribution": distribution,
        "by_department": sorted(by_dept.values(), key=lambda d: d["department"]),
    }
