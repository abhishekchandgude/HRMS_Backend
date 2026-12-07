from datetime import timedelta

from django.db.models import Count, Q
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.attendance.models import AttendanceRecord, RegularizationRequest
from apps.attendance.services import geofence_mode, local_today
from apps.core.permissions import IsTenantMember, Role
from apps.employees.models import Employee
from apps.employees.serializers import EmployeeLiteSerializer
from apps.employees.views import current_employee
from apps.leave import services as leave_services
from apps.leave.models import LeaveRequest
from apps.leave.serializers import LeaveBalanceSerializer, LeaveRequestSerializer
from apps.organization.models import Holiday


class DashboardSummaryView(APIView):
    """Role-aware counters and lists for the home page."""

    permission_classes = [IsTenantMember]

    def get(self, request):
        tenant = request.tenant
        role = request.membership.role
        me = current_employee(request)
        today = local_today(tenant)
        ctx = {"request": request}
        data = {
            "role": role,
            "today": str(today),
            "employee": EmployeeLiteSerializer(me, context=ctx).data if me else None,
        }

        # --- personal widgets (everyone) -------------------------------
        if me:
            rec = AttendanceRecord.objects.filter(employee=me, date=today).first()
            data["attendance_today"] = {
                "status": rec.status if rec else None,
                "check_in": rec.check_in if rec else None,
                "check_out": rec.check_out if rec else None,
                "can_check_in": rec is None or rec.check_in is None,
                "can_check_out": bool(rec and rec.check_in and not rec.check_out),
                "geofence": geofence_mode(tenant),
            }
            bals = leave_services.balances_for(me, tenant)
            data["leave_balances"] = LeaveBalanceSerializer(bals, many=True, context=ctx).data
            data["my_recent_leave"] = LeaveRequestSerializer(
                LeaveRequest.objects.filter(employee=me).select_related("leave_type", "approver")[:5],
                many=True,
                context=ctx,
            ).data
        data["upcoming_holidays"] = list(
            Holiday.objects.filter(date__gte=today, date__lte=today + timedelta(days=60))
            .filter(Q(location__isnull=True) | Q(location_id=me.location_id if me else None))
            .order_by("date")
            .values("name", "date", "is_optional")[:6]
        )

        # --- approver widgets ----------------------------------------
        if role in Role.APPROVERS:
            pending_leave = LeaveRequest.objects.filter(status="pending")
            pending_reg = RegularizationRequest.objects.filter(status="pending")
            if role == Role.MANAGER:
                pending_leave = pending_leave.filter(employee__manager=me) if me else pending_leave.none()
                pending_reg = pending_reg.filter(employee__manager=me) if me else pending_reg.none()
            data["pending_approvals"] = {
                "leave": pending_leave.count(),
                "regularization": pending_reg.count(),
            }
            data["pending_leave_preview"] = LeaveRequestSerializer(
                pending_leave.select_related(
                    "employee__designation", "employee__department", "leave_type"
                ).order_by("start_date")[:5],
                many=True,
                context=ctx,
            ).data
            team = Employee.objects.exclude(status=Employee.Status.EXITED)
            if role == Role.MANAGER:
                team = team.filter(manager=me) if me else team.none()
            recs = (
                AttendanceRecord.objects.filter(date=today, employee__in=team)
                .values("status")
                .annotate(n=Count("id"))
            )
            counts = {r["status"]: r["n"] for r in recs}
            total = team.count()
            marked = sum(counts.values())
            data["team_today"] = {
                "total": total,
                "present": counts.get("present", 0) + counts.get("half_day", 0),
                "on_leave": counts.get("on_leave", 0),
                "absent": counts.get("absent", 0),
                "not_marked": max(total - marked, 0),
            }
            data["on_leave_today"] = EmployeeLiteSerializer(
                team.filter(
                    leave_requests__status="approved",
                    leave_requests__start_date__lte=today,
                    leave_requests__end_date__gte=today,
                ).distinct()[:10],
                many=True,
                context=ctx,
            ).data

        # --- HR / admin org widgets -----------------------------------
        if role in Role.STAFF:
            emps = Employee.objects.all()
            data["org"] = {
                "headcount": emps.exclude(status=Employee.Status.EXITED).count(),
                "on_probation": emps.filter(status=Employee.Status.PROBATION).count(),
                "on_notice": emps.filter(status=Employee.Status.NOTICE).count(),
                "joined_this_month": emps.filter(
                    date_joined__year=today.year, date_joined__month=today.month
                ).count(),
                "exited_this_month": emps.filter(
                    date_exited__year=today.year, date_exited__month=today.month
                ).count(),
                "without_login": emps.exclude(status=Employee.Status.EXITED)
                .filter(user__isnull=True)
                .count(),
                "by_department": list(
                    emps.exclude(status=Employee.Status.EXITED)
                    .values("department__name")
                    .annotate(n=Count("id"))
                    .order_by("-n")[:8]
                ),
            }
            data["new_joiners"] = EmployeeLiteSerializer(
                emps.filter(date_joined__gte=today - timedelta(days=30)).order_by("-date_joined")[:5],
                many=True,
                context=ctx,
            ).data
            week = [today - timedelta(days=i) for i in range(6, -1, -1)]
            trend = (
                AttendanceRecord.objects.filter(date__in=week)
                .values("date")
                .annotate(
                    present=Count("id", filter=Q(status__in=("present", "half_day"))),
                    absent=Count("id", filter=Q(status="absent")),
                    on_leave=Count("id", filter=Q(status="on_leave")),
                )
            )
            by_day = {t["date"]: t for t in trend}
            data["attendance_trend"] = [
                {
                    "date": str(d),
                    "present": by_day.get(d, {}).get("present", 0),
                    "absent": by_day.get(d, {}).get("absent", 0),
                    "on_leave": by_day.get(d, {}).get("on_leave", 0),
                }
                for d in week
            ]
        return Response(data)
