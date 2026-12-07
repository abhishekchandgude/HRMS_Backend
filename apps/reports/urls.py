from django.urls import path

from . import views

urlpatterns = [
    path("headcount/", views.HeadcountReport.as_view(), name="report-headcount"),
    path("employees/", views.EmployeeDirectoryReport.as_view(), name="report-employees"),
    path("attendance/monthly/", views.AttendanceMonthlyReport.as_view(), name="report-attendance-monthly"),
    path("attendance/daily/", views.AttendanceDailyReport.as_view(), name="report-attendance-daily"),
    path("leave/summary/", views.LeaveSummaryReport.as_view(), name="report-leave-summary"),
    path("leave/requests/", views.LeaveRequestsReport.as_view(), name="report-leave-requests"),
]
